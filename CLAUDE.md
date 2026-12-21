# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Run the app locally (from the app/ directory)
cd app && uvicorn main:app --port 8000

# Unit tests (no server needed — they import the adapter and stub its API objects)
pytest tests/test_36_portaswitch_call_queues.py
pytest tests -q -p no:warnings

# Integration tests against a running adapter
pytest --server http://<host:port> --user <user> --password <pw> tests

# Formatting
black --line-length 119 <path>
```

`pytest` needs the app dependencies importable (`app/requirements.txt` plus
`tests/requirements.txt`); the unit tests add `app/` to `sys.path` themselves. `models.py`
imports pydantic and every adapter module is pulled in through `bss.adapters`, so even a
pure-unit test run needs `fastapi`, `pydantic*`, `httpx`, `google-cloud-firestore`, and
`PyJWT` present. `asyncio_mode = "strict"` — async tests carry an explicit
`@pytest.mark.asyncio`.

## This is the live adapter repository

`origin` is PortaOne Gerrit (`git.portaone.com:29418/porta-phone/adapter_python`), so
commits follow the corporate review process, not Conventional Commits — invoke the
**`gerrit-review`** skill before committing or sending anything to review.

`~/webtrit/multi-tenant-demo/adapter/webtrit_bss_adapter/` is an **older copy of this
same code** that has drifted (different `adapter.py`, `models.py`, `serializer.py`, and it
lacks `app/metrics.py`). Never read it for current behaviour and never edit it — this
repository is the one that ships.

## Architecture

A FastAPI app that translates WebTrit **Core**'s adapter API into whatever a specific
PBX/BSS speaks. Core is the only client; end-user apps never talk here directly.

- **`app/main.py`** — every route. Each handler validates the bearer token
  (`bss.validate_session`), gates the feature with `is_method_allowed(Capabilities.x)`,
  then delegates to the loaded adapter through `call_bss`.
- **`app/bss/models.py`** — the wire contract as pydantic models. It mirrors Core's
  OpenAPI spec (which Core generates from its Elixir `OpenApiSpexExt` schemas — there is
  no committed spec file on either side, see `core/rel/overlays/bin/gen_openapi_spec`).
  Sections marked `# adding this manually` are hand-written extensions.
- **`app/bss/adapters/__init__.py`** — `BSSAdapter`, the abstract base every vendor
  adapter subclasses. A method left unoverridden raises `NotImplementedError`, and
  nothing catches it — `call_bss` translates only `asyncio.TimeoutError`, and there is
  no exception handler — so it reaches the client as a **`500`**. The only `501` in the
  app comes from `is_method_allowed`, i.e. from a capability that is switched off.
- **`app/bss/adapters/`** — the vendor implementations: `portaswitch/` (the real one),
  plus `netsapiens`, `freepbx`, `ext_db_3cx` and `example` as a template.
- **`app/module_loader.py`** — which adapter loads is runtime config:
  `BSS_ADAPTER_MODULE` + `BSS_ADAPTER_CLASS`.
- **`app/app_config.py`** — `AppConfig.get_conf_val("Section", "Option")` reads an
  env var built by upper-casing and `_`-joining the path, so `("Capabilities", "VOICEMAIL")`
  is `CAPABILITIES_VOICEMAIL`. **Every config option is therefore an env var whose name is
  derived, never declared** — grep for the `get_conf_val` call to find one.

### Capabilities

Two layers, and both must say yes:

- `CAPABILITIES` on the adapter class — what this adapter has *code* for.
- `CONFIG_CAPABILITIES_OPTIONS` on `BSSAdapter` — the per-deployment switch and its
  default, resolved by `calculate_capabilities()`. A capability absent from the class
  list can never be switched on. Where the result lands differs per adapter:
  `BSSAdapter.initialize()` stores it in `self.capabilities`, while `PortaSwitchAdapter`
  computes it in `__init__` into `self._cached_capabilities` and serves that.

The result is served as `supported` in `GET /system-info` and is what Core forwards to
clients so they can show or hide a control. Several entries describe features that live
**entirely in Core** and that PortaSwitch knows nothing about — `conference` and
`conversationMute` are pure advertising, there only so a client can tell a new Core from
an old one. `voicemailSave` and `voicemailTrash` each have their own switch; Core does
not read `voicemailTrash`, but a client only sends `DELETE ?trash=true` when it is
advertised, so switching it off makes Delete immediate and permanent again.
`voicemailForward` is the one Core reads: it refuses forwarding when the entry is
absent, so switching that one off changes behaviour, not just what clients are told.
`voicemailForwardAdaptee` says how a forward is carried out: Core hands it to the Adaptee
(`POST /user/voicemails/{id}/forward`) instead of keeping a copy. It depends on
`voicemailForward`, which depends on `voicemail`; the dependencies are resolved until
nothing changes, so switching voicemail off drops all three.

`directPresence` (WT-1834) is the same kind of entry as `voicemailForward`, not the same
kind as `conference`: the feature is Core's own - presence exchanged between WebTrit apps
over PubSub, never reaching PortaSwitch - but Core *requires* the entry. A controller
whose tenant does not advertise it neither publishes its own status nor reads anyone
else's. There is no implicit default on the Core side, so an adapter that does not report
`directPresence` switches the feature off for every tenant it serves; `default=True` here
is what keeps an upgrade from doing that silently.

`calculate_capabilities()` copies the class list before editing it
(`capabilities = list(self.CAPABILITIES)`), and that copy is load-bearing: for the
PortaSwitch adapter the method **runs twice** — once in `__init__`, once in
`initialize()` — so editing the class attribute in place used to leave a
config-disabled capability missing from the shared list, where no later call could
switch it back on. Keep it a copy.

`example.py` overrides `calculate_capabilities` entirely and returns its class list
verbatim, so neither the config switches nor `CAPABILITY_DEPENDENCIES` apply there.
That is deliberate — the demo adapter advertises everything it codes for — but it also
means the documented template to copy does not honour either mechanism.

### PortaSwitch adapter

- **Two realms.** `api/account.py` acts as the signed-in subscriber (its access token is
  the session's); `api/admin.py` acts as the installation's admin account. Some data only
  one of them can see — the call-queue list, for instance, is admin-only, because the
  account realm returns just the caller's own membership row.
- **`async_http_api.py`** is the httpx/asyncio stack that only this adapter inherits
  (WT-1720). In-flight non-streamed requests are capped strictly below the connection-pool
  size, because a request cancelled while queued for a full pool permanently loses that
  pool slot (WT-1922). Streamed downloads hand their permit back once headers arrive.
  `MAX_KEEPALIVE_CONNECTIONS` is deliberately unset (WT-1973), which httpx reads as
  "as many as the pool holds": httpcore charges *active* connections against the
  keep-alive budget — its cleanup pass, run on every response close, drops an idle
  connection whenever the pool's **total** count exceeds that budget — so httpx's own
  default of 20 against a pool of 100 closed every connection the moment it answered,
  once more than 20 were open. One switch, one pool: a budget below the pool size buys
  nothing and costs a handshake per call. `keepalive_expiry` stays at httpx's 5 s and
  is not exposed, so a burst still reconnects after a lull; that is the known residual.
- **`failover.py`** — disaster-recovery site switching. When the sites report
  `operating_mode` (`generic.get_session_data`, BA-47641), a monitor polls both sites on
  wall-clock aligned ticks (`SITE_POLL_INTERVAL`) and is the only thing that switches:
  every replica asks at the same instant and gets the same answers, and requests go to
  the active site only, with no per-request retry on the other one. That matters because
  the secondary-site session sync (BA-47622) resolves a session used on both sites by
  last-write-wins, so pods that switched on their own request errors had one session on
  both sites and lost refresh tokens (WT-2201). Without `operating_mode` the tracker stays
  reactive: a connect error switches the pod and retries on the standby, a read timeout
  only probes the main site, and switching *back* waits for `normal`. It also owns the PortaBilling
  fault-code sets both realms read. `SESSION_AUTH_FAULTS` is the one that outlives the
  switch: PortaSwitch sessions are site-local, so after a failover every token the app
  still holds was minted by the other site and is refused. The admin realm logs in again
  and retries (`admin.py`); the account realm cannot — that session is the subscriber's —
  so `account.py` reports `401 access_token_expired`, and only for Bearer-authenticated
  calls (WT-1814). `Session/login`, `/refresh_access_token`, `/logout` and `/ping` pass
  their token as a *parameter*, not a header, and keep their own, more specific errors —
  `refresh_session`'s `refresh_token_invalid` among them. The one crossover is the Bearer
  `get_account_info` that `refresh_session` makes inside that same `try`: it now answers
  `access_token_expired`, which is the deliberate trade-off of mapping centrally. Carrying
  the session across sites is a platform gap (BA-47630 / BA-47622), not something the
  adapter can close.
  TLS verification is per site (WT-2035): `VERIFY_HTTPS_STANDBY` unset follows
  `VERIFY_HTTPS`, so `_send_rest_request` fetches the shared client **per target**
  (`_verify_for`) — the standby may run on the other verify key's pool, so a pod can
  hold two pools. The admission permit is still the main key's; that bounds the
  standby's pool too only because no connector in the process has the standby's verify
  value as its *main* one (admin and account share settings). Keep it that way.
- **Add-ons gate sign-in, and only the master account has them.** With
  `PORTASWITCH_ALLOWED_ADDONS` set, `_check_allowed_addons` refuses an account whose
  `assigned_addons` holds none of the configured names. An *alias* row carries no add-ons
  of its own and `Account/get_account_info(id=<alias>)` answers with that row, so both
  `authenticate` and `generate_otp` resolve `i_master_account` to the master account
  *before* the check. Skipping the check for a row that has `i_master_account` — which the
  adapter did between January and September 2026 — is what let every OTP sign-in by alias
  through the gate (WT-1926). Resolve, never skip.
  `i_master_account` is not only an alias's: a **beneficiary** (`billing_model` 4, an
  account with a sponsor) has it too, pointing at the sponsor. A beneficiary signs in as
  itself - own password, OTP and session - so `authenticate` and `generate_otp` do not
  resolve it. Its own row already lists the add-ons it inherits from the sponsor (seen
  on a live switch), so the add-on gate reads that row too. Resolving it like an alias
  checked the sponsor's password, which has none - `KeyError` and a 500 (WT-2209).
  The same holds wherever `i_master_account` is followed: `_read_device_limits` reads
  the beneficiary's own custom fields (they are per account, not inherited), and the
  contact lookup by number (`_resolve_master`) shows the beneficiary, not its sponsor.
  Every such site goes through `_is_beneficiary`.
- **OTP sign-in by email (WT-2212)** is a fallback, never a replacement: `generate_otp`
  looks the identifier up as an account id first, because in PortaBilling an id can
  itself be an address, and only on a miss, for an identifier shaped like one, searches
  the email field. There is no switch: an address used to answer 404 on every tenant.
  `Account/get_account_list`'s `email` filter is `=` unless the value holds a `%`
  (`Porta/Account.pm`), and the address goes without one (WT-2279): PortaBilling has no
  index on `Accounts.email`, `%addr%` could never use one, and an exact match can once
  it is added. So a field listing several addresses or in the `Name <address>` form no
  longer matches - a trade-off the first customer confirmed against its data. `_EMAIL_RE`
  refusing `%` is what keeps the filter exact; do not relax it. `get_total` stays 0: the
  count was a second full scan. `_find_account_by_email` still compares each row itself,
  refuses (`422 ambiguous_user_ref`) when several match, sending no code, pages through
  them all and refuses past `EMAIL_LOOKUP_MAX_ROWS` rather than decide on a partial
  list. It then re-reads the match with `get_account_info`, because the list rows carry
  no `assigned_addons` and the add-on gate would refuse every account.
- **The OTP channel is a list, tried in order (WT-2443).** `PORTASWITCH_OTP_DELIVERY_CHANNELS`
  (`sms`, `email`, default `email`) decides how `create_otp` sends the code. The next
  channel is tried only on `OTP_NO_RECIPIENT_FAULTS`, PortaBilling's own "this account has
  no email / no Alt. phone" faults, so the adapter never guesses which field PortaBilling
  reads for a recipient, and PortaBilling discards the code of a refused try
  (PortaBilling's own `_discard_otp`, `Porta/OTP/Operation/Abstract.pm`). Never move on for any other error or for `success: 0`: the code may
  have gone out, and a second channel would send a second one. An SMS `success` only
  means handed to PortaSIP. `delivery_from` stays the notification email and is `None`
  for an SMS, because Core's schema types it as an email.
- **Causes of refusing a call** (`callRefusalCauses`, `GET /user/call-refusal-causes`).
  Two admin reads, each behind its own `StaleTtlCache` (`stale_ttl_cache.py`, shared
  with the CRM lookup - use it for the next such read instead of another hand-made
  cache): `get_account_service_features` for the
  account's Voice calls service policy (`get_account_info` itself keeps
  `without_service_features` for the user info path - do not widen it), then
  `get_service_policy_info` for `sip.response_code_overrides`. The explanation id -> cause
  table is `CALL_REFUSAL_CAUSE_EXPLANATIONS` in `serializer.py`; a code of
  `CALL_OUTCOME_CODES` (403 and the codes of an ordinary call outcome) is never reported. A failed read serves the last
  answer for up to `CALL_REFUSAL_CAUSES_MAX_STALE`; with none that young it raises rather
  than answering an empty list, because Core keeps the answer.
- **`serializer.py`** — every PortaBilling payload → wire model conversion. Field names
  and date formats live here, not in `adapter.py`.

### `recording_id` carries two PortaBilling keys, not one

PortaBilling keys the two halves of a recorded call differently and offers no bridge
between them: the audio by `i_xdr` (`CDR/get_call_recording`, `i_xdr` required), the
transcript by `call_recording_id` — the xDR's `h323_conf_id` — in
`CDR/get_transcription`, which has no `i_xdr` variant in any realm, MR128 through
MR131. There is no xDR-by-id method anywhere and no `i_xdr` filter on any xDR list, so
given only an `i_xdr` the `call_recording_id` cannot be looked up. (FR-565's HLD did
specify adding `i_xdr`; its post-implementation note says the API requirements were not
implemented, because one xDR can still map to several recording files.)

Both keys sit side by side in the `Account/get_xdr_list` row and nowhere else, so
`Serializer.compose_recording_id` packs both into the `recording_id` the call history
hands out — base64url, because `h323_conf_id` holds spaces and Core interpolates path
params unescaped. `parse_recording_id` splits it back. A bare numeric id is one minted
before WT-1963: it still downloads, and the transcript answers 404 rather than
guessing. Do not "simplify" this back to `str(i_xdr)` — that silently removes the only
path to a transcript.

### Whether a call has a recording depends on the release

From MR129 on, `get_xdr_list` no longer sets `bit_flags` bit 64 for a recorded call
(IUN-1014). `with_cr_download_ids=1` does report recordings (WT-1939), but PortaBilling
builds it by listing the recording storage over SFTP for every recorded call — up to a
minute per page on a busy switch, and slower still before MR129 (WT-2241). It is never
sent. Instead `retrieve_calls` asks `get_xdr_list` a second time with
`call_recording=1`, a database filter on `Call_Recordings`, and marks the page rows it
returns (`_recorded_xdrs`, WT-2283). That request is narrowed to the `bill_time` of the
page's own rows — the field `from_date`/`to_date` filter on, `to_date` exclusive, hence
+1 s: the page's whole range with offset 0 would return the newest recorded calls, not
this page's. Below MR129 (`Generic/get_version`, cached an hour, a failure a minute)
there is no second request and bit 64 is read; do not read it on MR129+, it is stale
there. An unreadable version takes the second request: below MR129 `call_recording=1`
filters by that same bit, so it is correct everywhere.

### A call voicemail took is one history item (WT-2281)

PortaSwitch writes two xDRs on the callee's account for it, with one `call_id`: the
incoming leg that rang (missed/declined) and a forwarded leg (`bit_flags & 12 == 12`,
accepted) to the callee's own number, rated as `UMRECORD|<own number>`.
`Serializer.drop_own_number_forwards` drops the forwarded leg when the page or its margin
holds an incoming leg with the same `i_account`, `call_id` and `CLD` number - a real forward
(follow-me, transfer, Auto Attendant redirect) carries the target's `CLD`. Do not key it
on `destination`: it is the tariff's prefix (`UM` on one switch, `UMRECORD` on another)
and is not returned at all before MR128 (BA-41943). The list is ordered by `bill_time`,
so `retrieve_calls` reads `CALL_HISTORY_PAIR_MARGIN` rows past each edge of the page to
match a pair a page edge splits; those rows are never returned. A pair split by the
`time_from`/`time_to` edge stays unmatched. `total` stays the switch's count, so a page
can come back short; lowering it would drop the last page from a client's count.

### A number lookup stays within the user's customer (WT-2333)

`get_account_list` sends `get_only_real_accounts=1`, so an alias row is never in it, and
`retrieve_contacts_v2` finds a number - main or alias - with `get_account_info(id=...)`, which
has no customer filter and searches the whole switch. Its result, an alias followed to its
owner, is kept only when `_is_own_customer` finds its `i_customer` in `all_i_customers`;
without it a lookup exposed another customer's account, extension and SIP status. Do not
drop the check, and do not add another `get_account_info(id=...)` without it.

`_account_by_number` then reads the row again with `get_account_list(id=...)` in the
account's own office. That is not redundant: `get_account_info` has no `alias_list` and
returns closed accounts too, and the list's filters are what keeps a closed account from
being shown as a contact. Asking `get_account_list` of every office instead, as the lookup
did before WT-2117, cost a request per office for every number.

### A phonebook entry shows only an account of the user's scope (WT-2518)

In the `phonebook` and `phone_directory` modes `_get_number_to_customer_accounts_map_for_numbers`
matches each entry's number to an account, and the list then shows that account's name,
email, extension and SIP status. It matches only an account of the user's customer, an office
of its hierarchy or a customer of `CONTACTS_SELECTING_CUSTOMER_IDS` - the rule of the lookup
by id (`_is_listed_contact`, WT-2427), so the list never shows what the lookup refuses; the
listed customers count only in these two modes, in the lookup too. Without the setting each
number goes to `get_account_info(id=...)` (through `_gather_limited`), so the customer is
checked there, and an alias is followed to its master, a beneficiary not (WT-2209). With it
the user's offices (`_get_group_accounts`) are read before the listed customers, and a number
is matched to a row's main `id` or to an entry of its `alias_list` (an alias has no row of its
own there); a listed customer that is one of the offices is skipped only when that read
succeeded, because operators listed their own customer to get colleagues matched. Before
WT-2518 the first leaked any account on the switch and the second left the user's own
colleagues bare and every alias unmatched.

### Contacts of an office hierarchy cost a request per office (WT-2117)

PortaBilling has no call for the accounts of a whole hierarchy: `get_account_list` filters
by one `i_customer` (an unknown filter such as `i_main_office` is ignored silently and
returns the whole environment), and `get_peers_contact_list` covers only the own and the
main office. So a hierarchy is read one office at a time, and the code keeps that cheap:

- **`get_total` only after a full page.** On MySQL `get_total=1` makes PortaBilling count
  the accounts of every environment of the installation (`CountAccountsNumberPerEnv`) on
  every call, so its cost grows with the installation, not with the customer asked about.
  `_fetch_accounts_by_customer`
  asks for the first page without it and decides by "a page shorter than the limit is the
  last", which it always did for a short first page; a full page asks for the total once,
  with a one-row request, and the other pages go in parallel as before (asking it with the
  second page would put a page of wait before them). Search keeps `get_total`: its total goes to the client. Older
  releases returned short pages while more rows existed (BA-43299, BA-43401, fixed in
  mr115-6 / mr120-1 / mr121-0), but only with filters this read does not send.
- **The cache is per office, the refresh per group.** A group is a hierarchy keyed by its
  main office, or one customer keyed by itself. Stale offices of a request are re-read by one
  task per group through `_gather_limited`; a task per office used to start hundreds at
  once. While a group is asked for (`CONTACTS_GROUP_IDLE_TIMEOUT`), `_keep_group_warm`
  re-reads its existing entries before they leave the stale window, so a request does not
  read every office itself. It skips offices with no entry on purpose. Only a group costly
  to read is kept warm (`_is_costly_to_read`: more than `FANOUT_LIMIT` offices, or an
  office of a full page or more): one read in a single parallel round costs a request
  nothing it would notice, and warming it would serve a rare poll (every 30 minutes with
  hybrid presence) a list up to 9 x TTL old instead of reading the switch anew.
- **All of it is per process.** The cache, the refresh tasks and the warm task live in one
  adapter process, so with several replicas each reads on its own (the load on PortaBilling
  multiplies) and serves its own snapshot, up to the stale window apart. The README says so
  under "Contacts cache"; `shutdown()` cancels the tasks before the HTTP clients close.
- **The hierarchy is cached** for `OFFICE_HIERARCHY_CACHE_TTL` (a setting, 600 s by
  default, 0 for a read on every request), only with the cache on: `CONTACTS_CACHE_TTL=0`
  touches no cache state at all, which the tests that bypass `__init__` rely on. A failed
  lookup is not cached.
- **Finding a contact does not ask every office.** A lookup by number costs
  `get_account_info` plus one `get_account_list` (see the WT-2333 section), and with the
  cache on a number of an account already cached costs nothing
  (`_cached_accounts_by_number`, servable entries only, never a read). It keeps every
  account a number belongs to - a number can be one account's extension and another's main
  number or alias - and answers only with the whole group cached: with an office missing,
  that office's account would be hidden, so every number goes to the switch. A `search` with
  the cache on runs over the cached directory in memory, whatever `sms_capable` says; the
  field queries cost five requests per office for every keystroke. The in-memory search
  lists matches in the order of those queries' fields, a number match first.

### Callers waiting are keyed by `i_c_queue`, not `huntgroup_id`

`count_callers_waiting` keys a `queued` call of `CallControl/get_sip_calls_list` by
`queue_info.i_c_queue` and `_build_queues` matches it to `assigned_callqueue.i_c_queue`.
`callee.huntgroup_id` marks the callee's hunt group *membership*, not routing
(`Porta/SIP/CallControl.pm`), so a caller queued via an auto attendant has none and was
never counted (WT-2293).

### Voicemail is an IMAP mailbox, and that shapes the whole feature

PortaBilling exposes exactly five mailbox calls (`api/account.py`):
`get_mailbox_message_list` (filterable only by `from_date`/`to_date`),
`get_mailbox_message_details`, `get_mailbox_message_attachment` (`wav`/`mp3`/`au`),
`set_mailbox_messages_flag` and `delete_mailbox_messages`.

Consequences that are easy to get wrong:

- **There are no folders.** The list is flat. `flags` on each message is the only
  per-message state, and `set_mailbox_messages_flag` accepts only `Seen`, `Answered` and
  `Flagged` (`types.py`). `\Deleted` is not reachable.
- **`saved` is `\Flagged`.** That keeps the state in PortaSwitch, shared across the
  subscriber's devices and consistent with the UM webmail, and costs no storage anywhere.
- **`delete_mailbox_messages` is permanent** — there is no trash, and nothing to restore
  from.
- **There is no forward API**, and none of the flags can carry one.

So a **Trash** folder and **forwarding** cannot be implemented here at all: both are
Core-side features. Core keeps the per-user trash state and, for a forward, downloads the
attachment through `GET /user/voicemails/{id}/attachment` and stores that one copy itself.
This adapter's share of the feature is `saved` and the capability flags; do not add a
`folder` query parameter here, because only Core knows what is in the trash and the
partitioning has to happen where both halves of the state are.

The same mailbox is real e-mail: a flag set here is visible in the subscriber's UM
webmail and any IMAP client, which is why repurposing `Answered` to mean anything else
would corrupt what they see.

### A fax is fetched by `file_name`, never by `format` (WT-2227)

`get_mailbox_message_attachment`'s `format` is audio-only. For a fax message asked
without `file_name` PortaBilling ignores it and answers a ZIP of every fax file; with
`file_name` it answers that one file under its own MIME type. So `pdf`/`tiff`/`png` (or
no format) reads the details first and asks for the fax file by name, and an audio
format answered with a ZIP is a fax: it is released and refused with
`unsupported_file_format`. A fax filed as one file per page stays the ZIP - serving
page one would pass a part off as the whole fax. Voice with an audio format still costs
one call; keep the details call off that path.

### A vanished `message_uid` is not reported as missing

A message deleted straight on PortaSwitch - over the IVR, from the UM webmail, from
another device - leaves every client's list stale, and PortaBilling does not answer
"not found" for the id that list still shows. `get_mailbox_message_details` returns
**200 describing a different message of the same mailbox**, stripped of `subject`,
`from`, `to` and `voicemail_duration`; `get_mailbox_message_attachment` returns a JSON
body instead of the media file, which `decode_response` hands back as a dict (WT-1992).

So both read paths verify what came back before using it - the details record against
the requested `message_uid` *and* for the presence of `from`/`to`, the attachment for
being a `(content_type, iterator)` pair - and report a mismatch as
`404 message_not_found`. The id half is the load-bearing one: the stripped record
happens to raise `KeyError: 'from'`, but everything `get_voicemail_message` needs is
present, so a *complete* foreign record would be served as a 200 under the requested
id. Do not replace the check with a tolerant `.get("from")` - `sender`/`receiver` are
required by `VoicemailMessageDetails`, so that only moves the failure into pydantic
and, worse, hides the wrong-message answer.

### NetSapiens adapter

Checked against the NetSapiens developer sandbox (v45). Things that are easy to break:

- **Tokens are keyed by `user_id`.** `NetsapiensAPI.user_id` overrides the base
  `str(user)`, which includes the password and the client: a token stored at sign-in was
  never found again by the calls that pass only `user_id`.
- **The password sign-in needs the domain's OAuth client.** `authenticate` refuses
  without `client_id` / `client_secret`, because nothing would check the password; the
  delegated token (`login_delegated`, domain API key) must never stand in for it there.
  Everything after sign-in (SSO, a token lost on restart) uses the delegated token.
- **The device name decides incoming calls.** NetSapiens' `<OwnDevices>` rings only
  `<user>`, `<user>` + one letter or its own suffixes (`wp`); a `…wt` device registers but
  never rings. Hence a one-letter `device_filter`. The device is `<user><suffix>` exactly:
  matching names that end with the suffix took NetSapiens' web phone `1001wp` for `p`.
- **One registration per device.** NetSapiens sends calls, CANCEL and BYE only to the
  latest registration of a device, so `mobile_device_filter` gives the mobile app a device
  of its own; Core names the app type in `X-PortaPhone-App-Type` on `GET /user`.
- **The app's device is created once.** At sign-in Core and the app ask for the user at the
  same moment, and two creates of the same device close together leave NetSapiens' SIP
  authentication with another password than its API answers: every REGISTER gets 401. So
  `_app_device` creates under a per-(user, suffix) lock and looks again inside it, takes a
  409 as "another replica created it", and saves the password of a new device once more
  (a PUT of the same value), which brings the SIP side back in line.
- **CDR direction is relative to the user.** `call-direction` is not "incoming for this
  user": the same call has 1 or 2 depending on its outcome. Direction comes from comparing
  `call-orig-user` with the user's extension; the user fields arrive as numbers.
- **Numbers lists are never null.** Core maps over `numbers.sms` / `additional`; `null`
  fails the sign-in.
- **Voicemail sender** is `voicemail-from-user` in the live API, not the `FromUser` the
  API reference shows.
- **Voicemail sizes are KB.** The API contract says so and Core holds the declared size
  against `VOICEMAIL_FORWARD_MAX_SIZE_KB`; bytes made every forward fail with
  `attachment_too_large`.
- **Forwarding is NetSapiens' own, and needs the contact lookup.** The adapter
  advertises `voicemailForwardAdaptee`, so Core calls `POST /user/voicemails/{id}/forward`
  and NetSapiens puts the message into the recipient's mailbox. NetSapiens forwards only
  a saved message: an unheard one is saved first, so forwarding marks it heard. Core
  checks the recipient with `GET /user/contacts/{id}` (`retrieve_contact_by_user_id`); a
  501 there refuses the forward. NetSapiens answers 507 for a full mailbox and for an
  unknown user alike, so the adapter looks the recipient up first (`_user_exists`). A Core that keeps its own copy instead asks for mp3,
  re-encoded with sox here (the image installs it).
- **Contacts carry DIDs, history knows the mailbox.** DIDs are not on the users: one
  `/phonenumbers` read per request gives every user's DIDs, put on the user and on the
  contacts (the first as main), so a caller ID that is a colleague's DID matches a contact.
  An incoming CDR that ends on the user's own mailbox (`VMail`, `SpeakAccount`) is a
  missed call; the "X" before a transferred-to user is stripped from the callee.
- **Call queues: the change shows a moment later.** An agent is a user (`1001@domain`) or
  a device (`sip:1001a@domain`, URL-encoded in the login/logout path); `automatic` /
  `offnet-automatic` is logged in, `manual` / `disabled` is not. Login and logout answer
  202 and the agent rows change a second or two later, so the adapter keeps the state
  asked for per (domain, queue, agent) and lays it over every read until NetSapiens shows
  it or `CALL_QUEUE_APPLY_WINDOW` (10 s) passes. Do not drop the 5 s cache on a change:
  the next poll would cache the old rows and the switch would flip back.
- **SIP subscriptions need a strict PBX in mind.** NetSapiens answers a SUBSCRIBE whose
  From host is not the domain with 403, and a dialog SUBSCRIBE without
  `Accept: application/dialog-info+xml` with 489. Janus now sends the registered
  identity as From (RFC 3261 section 8.1.1.3) and Core sends Accept (RFC 6665 section
  3.1.3); with older ones `sipDialogs` / `sipMwi` do nothing on NetSapiens.

- **API v1 is a translation, not a second adapter.** `netsapiens_v1.NetsapiensV1Backend`
  answers the v2 requests of `_ns` (and of the v2-only API client calls, through
  `_find_app_device` / `_domain_users` / `_cdr_rows`) with v1 data in v2 shapes, so a
  fix of the logic serves both. Easy to break on v1: a voicemail is moved by
  `audio update` with `new_type` and `index` = the file name with `.wav` (without it
  NetSapiens answers 202 and does nothing); an agent logs in or out by `agent update`
  with `device` = `device_aor` = `1001@domain` (with `sip:` NetSapiens creates a second,
  device agent instead); v1 tokens are opaque, so v1 sessions use the adapter's own
  access token, and a token with the adapter's `iss` that does not verify is refused
  here, never sent to NetSapiens. That token carries the user's own NetSapiens token
  (and the refresh token its refresh token), sealed with a key derived from
  `SECRET_KEY_BASE`; `validate_session` hands it to `_ns` through `_user_tokens`, keyed by
  user, because the adapter methods get only the user id. Every request of a signed-in
  user goes with it only (`_as_user`), never with the admin credential, which serves only
  requests without a signed-in user (SSO); a read of the whole domain (`_domain_call`) only
  for Office Manager / Reseller / Super User scope, else the user's own view, which is
  cached per user (`per_user`, also in `_call_queues_cache`) and never
  served to another user. A scope refusal is 403, or 401 with "Invalid Scope [APP001]"
  (42.x); a 401 without it refuses the token itself (`UserTokenRefused` ->
  `access_token_expired`) - do not merge the two. A Basic User's token needs `user` on
  `recording read` and `device=<user>@<domain>` without `sip:` on `agent read`. A v1
  recording is found by call id alone: the backend serves it only for a call of the
  user's own history. `cdr2 read` on 42.x answers no rows for a `start_date` without an `end_date` (the v45 sandbox does): always send both. Short domains and the `*` entry
  (`domain_suffix` required) are for API v1 entries only; v2 entries match exactly.

## Documentation rules

When adding a config option, a route, a capability or any user-facing behaviour:
- document the option in `README.md` (its env-var name is derived by `get_conf_val`, so it
  is invisible unless written down);
- keep the route's FastAPI `description`/`response_model` accurate — that text *is* the
  published OpenAPI spec;
- update this file when a load-bearing constraint changes;
- add it to the Helm chart, Gerrit `porta-phone/addon_mart_scheme`, `webtrit-addon-mart/`:
  `chart/values.yaml` and `chart/templates/_adapter.tpl`, and for the iPaaS form
  `templates/wt.yaml` and both `*-config-schema.json`. The GitHub `webtrit_deploy_internal`
  is an old copy that no longer ships.

This applies to every change — documentation is part of the definition of done.
