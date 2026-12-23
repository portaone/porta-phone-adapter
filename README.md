# An adapter between WebTrit and external VoIP system or PBX
## Overview
This is an application that serves as a mapper of API requests
from WebTrit cloud back-end to a 3rd-party system (e.g. hosted PBX)
to retrieve the data about users, so they can use WebTrit's
mobile or web dialer.

The idea is to expand it with additional modules for conecting to
specific types of systems.

More details about how (and why) WebTrit connects to external VoIP
or BSS systems in this [blog article](https://webtrit.com/insights/webrtc-softphone-third-party-voip-switches-cloud-pbx-systems/)

## What's included
* general FastAPI application that processes API requests from WebTrit
* bss/connectors/example.py module which mimics the functionality of
connecting to a real system. User info is stored in the source code and 
info about other extensions or previously made calls is generated randomly.
* set of tests (in tests/ folder) which you can use to test your own 
adapter once it is ready
* Dockerfile for packaging

## Usage
### With an "example" module
* cd app
* docker build -t xyz .
* make your container running on a public IP address (I assume 1.2.3.4)
* Verify that things are working on by
pytest --server http://1.2.3.4 tests
* Apply http://1.2.3.4 in the configuration of your WebTrit instance, so it
sends requests to your API

### Creating your own adapter
* Create your own module xyz in bss/adapters/ folder (use example.py as a template) and define a class (inherited from BSSAdapter) called XYZAdapter
* set BSS_ADAPTER_MODULE environment variable to bss.connectors.xyz
* set BSS_ADAPTER_CLASS environment variable to the name XYZAdapter
* set additional variables as needed (e.g. path to the REST API of your VoIP system)
* start the app ```
cd app
uvicorn main:app --port 8000
```
* test it: ```
pip install pytest-lazy-fixture
pytest --server http://<your-server-ip-and-port> --user user1 --password xyz tests
```

## Capability switches

`GET /system-info` reports a `supported` list, and WebTrit Core passes it to the client
apps so they can show or hide a control. Two things decide what is in it: the
`CAPABILITIES` list on the adapter class (what the adapter has code for) and a
per-deployment env variable for each entry (whether this installation offers it).

The env variable name is `CAPABILITIES_<OPTION>` — prefixed with `<APP_NAME>_` when an
`APP_NAME` is set — where the options and their defaults are
`CONFIG_CAPABILITIES_OPTIONS` in `app/bss/adapters/__init__.py`. Values are read as
booleans (`1`/`true`/`yes`/`y`). A capability the adapter class does not list cannot be
switched on.

Presence (WT-1834):

| Variable | Default | Purpose |
|---|---|---|
| `CAPABILITIES_DIRECT_PRESENCE` | `true` | Presence exchanged between WebTrit apps over Core's own PubSub. Never touches SIP or PortaSwitch |
| `CAPABILITIES_SIP_PRESENCE` | `true` | Presence over SIP PUBLISH/SUBSCRIBE, from the user's subscription book |
| `CAPABILITIES_SIP_DIALOGS` | `true` | Dialog-info subscriptions: Call Pull and contact BLF |
| `CAPABILITIES_SIP_MWI` | `true` | `message-summary` subscription to the user's own voicemail box, which the new voicemail push and list refresh run on. Needed when PortaSwitch's `MediaServer.mwi_backward_compatibility` is off (the default since mr113); dropped with `CAPABILITIES_VOICEMAIL` off |

The four are independent. `directPresence` describes Core behaviour rather
than PortaSwitch behaviour, but unlike `conference` it is not advertising: Core requires
the entry, so switching it off stops a controller publishing its own status and reading
anyone else's. Leave it on unless a deployment is large enough that app-to-app presence
is not worth its cost.

Voicemail (WT-1878):

| Variable | Default | Purpose |
|---|---|---|
| `CAPABILITIES_VOICEMAIL` | `false` | The voicemail screen at all. Every voicemail functionality below is dropped when this is off |
| `CAPABILITIES_VOICEMAIL_SAVE` | `true` | Marking a message as saved, independent of whether it was heard. Backed by the IMAP `\Flagged` flag on the PortaSwitch mailbox |
| `CAPABILITIES_VOICEMAIL_TRASH` | `true` | Delete moves a message to a trash it can be restored from. Implemented and stored by Core. Off, clients delete immediately and permanently |
| `CAPABILITIES_VOICEMAIL_FORWARD` | `true` | Passing a message on to another user. Implemented and stored by Core — the mailbox has no forward API |

`voicemailTrash` and `voicemailForward` describe Core behaviour, not PortaSwitch
behaviour; they are advertised here only so a client can tell a Core that speaks them
from one that does not.

Call recordings (WT-1963):

| Variable | Default | Purpose |
|---|---|---|
| `CAPABILITIES_RECORDINGS` | `false` | Downloading the recording of a call |
| `CAPABILITIES_TRANSCRIPTION` | `false` | The speech-to-text transcript of that recording |

`transcription` depends on `recordings`: the transcript is keyed by an id that only a
call history row carrying a recording gives out, so switching recordings off drops it
too. It is off by default because transcription is a PortaSwitch service feature the
deployment subscribes to and is charged for — turning it on where it is not configured
makes clients offer a control that answers 404.

With `recordings` off, `GET /user/history` returns `recording_id: null` for every call
(WT-2048): the recording route answers 501 then, so an id would only make clients offer
a player that cannot play.

Other switches:

| Variable | Default | Purpose |
|---|---|---|
| `CAPABILITIES_SIGNUP` | `false` | Self sign-up of new users (`POST /user`) |
| `CAPABILITIES_PASSWORD` | `true` | Sign-in with login and password (`POST /session`) |
| `CAPABILITIES_OTP` | `false` | Sign-in with a one-time password (`POST /session/otp-create`, `/session/otp-verify`) |
| `CAPABILITIES_AUTO_PROVISION` | `false` | Sign-in with a config token (`POST /session/auto-provision`). Not coded by the PortaSwitch adapter |
| `CAPABILITIES_CDRS` | `false` | Call history (`GET /user/history`). Off, the route answers an empty list |
| `CAPABILITIES_EXTENSIONS` | `true` | The contact list (`GET /user/contacts`). Off, the route answers an empty list |
| `CAPABILITIES_CUSTOM_METHODS` | `false` | `POST /custom/public/…` and `/custom/private/…` — for PortaSwitch, `custom-pages` (the self-config portal) and `external-page-access-token` |
| `CAPABILITIES_INTERNAL_MESSAGING` | `true` | Chat between WebTrit users. A Core feature; the adapter has no route behind it |
| `CAPABILITIES_SMS_MESSAGING` | `false` | SMS conversations. A Core feature; the adapter has no route behind it |
| `CAPABILITIES_USER_EVENTS` | `false` | `POST /user/events`. Not coded by the PortaSwitch adapter |
| `CAPABILITIES_NOTIFICATIONS` | `false` | The in-app notification list. A Core feature; the adapter has no route behind it |
| `CAPABILITIES_NOTIFICATIONS_PUSH` | `false` | Core sends a push notification for a new notification or sign-in only while this is on |
| `CAPABILITIES_CONFERENCE` | `false` | Merging calls into a conference. Happens entirely in Core and Janus — advertising only (WT-783) |
| `CAPABILITIES_CONVERSATION_MUTE` | `true` | Muting one chat or SMS conversation. Stored and enforced by Core — advertising only (WT-1880) |
| `CAPABILITIES_CALL_CENTER` | `false` | The "My Queues" screen (`/user/queues`, WT-1881) |
| `CAPABILITIES_DIAL_COLLEAGUES_ON_EXTENSION` | `false` | Core calls a colleague dialled on a DID (their main or an additional number) on the extension instead; on by default for NetSapiens, whose dial plan routes a call to a DID like an external one and drops the video of a call that starts with it |
| `CAPABILITIES_CALL_REFUSAL_CAUSES` | `true` | Which SIP response code stands for which reason of refusing an outgoing call (`GET /user/call-refusal-causes`). See [Causes of refusing a call](#causes-of-refusing-a-call-portaswitch) |
| `CAPABILITIES_SESSION_AUTO_TERMINATE` | `true` | Lets users choose after how many idle days Core ends their sessions. Stored and enforced by Core, which refuses the setting while this is off (WT-1789) |

## PortaSwitch adapter settings

The PortaSwitch adapter (`BSS_ADAPTER_MODULE=bss.adapters.portaswitch`,
`BSS_ADAPTER_CLASS=PortaSwitchAdapter`) reads its settings from env variables through
pydantic (`app/bss/adapters/portaswitch/config.py`). Names are used exactly as
listed and are case-insensitive. Booleans are read by pydantic
(`true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`), and lists are separated by `;`. The four
variables without a default are mandatory — the adapter does not start without them.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `PORTASWITCH_ADMIN_API_URL` | yes | — | Base URL of the PortaBilling admin realm API, e.g. `https://pbx.example.com` (`/rest/…` is appended) |
| `PORTASWITCH_ADMIN_API_LOGIN` | yes | — | Login of the PortaBilling admin user the adapter acts as |
| `PORTASWITCH_ADMIN_API_TOKEN` | yes | — | API token of that admin user. Also the key that encrypts the admin session stored with a pending OTP |
| `PORTASWITCH_ACCOUNT_API_URL` | yes | — | Base URL of the PortaBilling account realm API |
| `PORTASWITCH_SIP_SERVER_HOST` | no | `127.0.0.1` | SIP server host handed to the apps in the user's SIP settings — set it for any real deployment |
| `PORTASWITCH_SIP_SERVER_PORT` | no | `5060` | SIP server port handed to the apps |
| `PORTASWITCH_VERIFY_HTTPS` | no | `true` | Whether to verify the PortaBilling API's HTTPS certificate |
| `PORTASWITCH_API_TIMEOUT` | no | `25` | Timeout in seconds for each PortaBilling API request, applied to connect, read, write and pool alike. Blank, non-numeric or non-positive falls back to 5 s connect / 25 s read (WT-1717) |
| `PORTASWITCH_MAX_CONNECTIONS` | no | `100` | See [Outbound connection pool](#outbound-connection-pool-portaswitch) |
| `PORTASWITCH_MAX_KEEPALIVE_CONNECTIONS` | no | unset | See [Outbound connection pool](#outbound-connection-pool-portaswitch) |
| `PORTASWITCH_ADMIN_API_URL_STANDBY` | no | unset | Admin API URL of the disaster-recovery standby site. Failover is on only when both standby URLs are set; with one of them set it stays off and a warning is logged (WT-1654) |
| `PORTASWITCH_ACCOUNT_API_URL_STANDBY` | no | unset | Account API URL of the standby site |
| `PORTASWITCH_VERIFY_HTTPS_STANDBY` | no | unset — follows `PORTASWITCH_VERIFY_HTTPS` | See [Standby site certificate verification](#standby-site-certificate-verification-portaswitch) |
| `PORTASWITCH_SITE_RECHECK_INTERVAL` | no | `60` | Minimum seconds between probes of the main site's `operating_mode` while running on the standby; a probe starts only when a request arrives. Used only while the sites do not report `operating_mode` |
| `PORTASWITCH_SITE_SWITCH_BACK_THRESHOLD` | no | `2` | Consecutive `normal` probes (or monitor ticks, when the sites report `operating_mode`) needed to switch back to the main site (at least 1) |
| `PORTASWITCH_SITE_POLL_INTERVAL` | no | `10` | Seconds between site monitor ticks when the sites report `operating_mode` (BA-47641). Ticks are aligned to the wall clock, so every replica polls both sites at the same instant; requests then go to the active site only |
| `PORTASWITCH_SITE_MAIN_DOWN_THRESHOLD` | no | `3` | Consecutive monitor ticks on which the main site does not answer (or reports `secondary`) while the standby answers, before traffic moves to the standby. A standby that reports `standalone` moves traffic at once |
| `PORTASWITCH_SIGNIN_CREDENTIALS` | no | `self-care` | Which account fields password sign-in checks: `self-care` — `login` and `password`; `sip` — `id` and `h323_password`. An unknown value means `self-care` |
| `PORTASWITCH_CONTACTS_SELECTING` | no | `accounts` | Source of the contact list: `accounts` (the customer's accounts), `extensions` (its extensions), `phonebook` (the user's phonebook) or `phone_directory` (the phone directories). An unknown value means `accounts` |
| `PORTASWITCH_CONTACTS_SELECTING_EXTENSION_TYPES` | no | all — `Unassigned;Account;Group` | `extensions` mode only: which extension types are listed. An unknown name is read as `Unassigned` |
| `PORTASWITCH_CONTACTS_SELECTING_CUSTOMER_IDS` | no | empty | `phonebook` and `phone_directory` modes: an entry whose number is an account of the user's own customer or an office of its hierarchy shows that account's details; these `i_customer`s (separated by `;`) are matched too, by scanning their account lists. An account of any other customer is never matched: the entry stays a plain one with its own name (WT-2518). Empty, each number is looked up on its own, 10 at a time. Filled in, the user's offices are read through the contacts cache, so with an office hierarchy keep `PORTASWITCH_CONTACTS_CACHE_TTL` above 0. An alias shows its master in both cases. Other modes ignore it, the lookup by id included |
| `PORTASWITCH_CONTACTS_SKIP_WITHOUT_EXTENSION` | no | `false` | `accounts` mode only: leave out accounts that have no extension |
| `PORTASWITCH_CONTACTS_CACHE_TTL` | no | `0` — no cache | Seconds to reuse a customer's account list for contacts before reading it again. Pick a value well above one full read (WT-1922). An older list is still served, and re-read behind the request, up to 10 times this; with the cache on, the offices of a hierarchy are re-read by one background task, 10 at a time; a hierarchy of more than 10 offices, or a customer of 1000 accounts or more, is kept from reaching that limit while anybody in it asked for contacts in the last hour; and which offices make up a hierarchy is reused for `PORTASWITCH_OFFICE_HIERARCHY_CACHE_TTL`; a contact search runs over the cached list, and a lookup by number answers from it the numbers it holds. Without the cache a search costs five requests per office for every keystroke, so a customer with an office hierarchy needs the cache on; with it, the first search after a restart reads every office once (WT-2117). The cache is per replica, see [Contacts cache](#contacts-cache-portaswitch) |
| `PORTASWITCH_OFFICE_HIERARCHY_CACHE_TTL` | no | `600` | Seconds to reuse which offices make up an office hierarchy, the main office and its branches, before asking the switch again. Used only with `PORTASWITCH_CONTACTS_CACHE_TTL` above 0. A branch office added, removed or moved shows in the contacts this much later at most, so lower it for a customer whose offices are being rearranged. `0` reads the hierarchy on every contacts request, two more requests each. An empty or invalid value means the default (WT-2117) |
| `PORTASWITCH_CONTACTS_CUSTOM` | no | empty | Extra contacts appended in every mode: JSON objects separated by `;`, each `{"name": "…", "number": "…"}` |
| `PORTASWITCH_CALL_HISTORY_DEFAULT_WINDOW_HOURS` | no | `24` | See [Call history date range](#call-history-date-range-portaswitch) |
| `PORTASWITCH_HIDE_BALANCE_IN_USER_INFO` | no | `false` | Leave the balance out of the user info |
| `PORTASWITCH_SELF_CONFIG_PORTAL_URL` | no | unset | When set, `POST /custom/private/custom-pages` offers a "Self-config Portal" page at this URL with `?token=<access token>` appended. Needs `CAPABILITIES_CUSTOM_METHODS` |
| `PORTASWITCH_ALLOWED_ADDONS` | no | empty — no restriction | See [Add-on restricted sign-in](#add-on-restricted-sign-in-portaswitch) |
| `PORTASWITCH_OTP_DELIVERY_CHANNELS` | no | `email` | See [OTP code by SMS](#otp-code-by-sms-portaswitch) |
| `PORTASWITCH_DEFAULT_ACCOUNT_MAX_DEVICES` | no | unset — no limit | See [Device and session limits](#device-and-session-limits-portaswitch) |
| `PORTASWITCH_DEFAULT_ACCOUNT_MAX_DEVICE_SWITCHES` | no | unset — no limit | See [Device and session limits](#device-and-session-limits-portaswitch) |
| `PORTASWITCH_DEVICE_LIMITS_CACHE_TTL` | no | `60` | See [Device and session limits](#device-and-session-limits-portaswitch) |
| `PORTASWITCH_CRM_HOST_CUSTOM_FIELD` | no | empty — not read | See [CRM of the company](#crm-of-the-company-portaswitch) |
| `PORTASWITCH_CRM_EVENTS_SECRET` | no | empty — off | See [Call events for CRM call logging](#call-events-for-crm-call-logging-wt-2352) |
| `PORTASWITCH_CALL_REFUSAL_POLICY_CACHE_TTL` | no | `300` | See [Causes of refusing a call](#causes-of-refusing-a-call-portaswitch) |
| `PORTASWITCH_CALL_REFUSAL_CAUSES_CACHE_TTL` | no | `300` | See [Causes of refusing a call](#causes-of-refusing-a-call-portaswitch) |
| `OTP_IGNORE_ACCOUNTS` | no | empty | Sign-in identifiers whose OTP is accepted even when PortaBilling rejects the code — test and review accounts only |
| `OTP_STORAGE_COLLECTION` | no | unset — process memory | Firestore collection that keeps pending OTPs. Unset, they live in the process's memory, which breaks OTP sign-in when more than one instance serves requests |
| `OTP_STORAGE_TTL_MINUTES` | no | `30` | Firestore only: the `expires_at` written on each pending OTP. Cleanup needs a Firestore TTL policy on that field |
| `JANUS_SIP_FORCE_TCP` | no | `false` | Hand the apps TCP instead of UDP as the SIP transport |
| `ENABLE_ON_DEMAND_SESSION_MIGRATION` | no | `false` | Migrating sessions of an older adapter: a non-JWT access token answers "session upgrade needed" instead of "invalid", and a refresh token made only of digits is looked up in the hash table and, if absent, taken as an `i_account` itself; either way it is exchanged for a new session of that account without a password. Builds a table of a million hashes at start-up |

## FreePBX adapter settings

The FreePBX adapter (`BSS_ADAPTER_MODULE=bss.adapters.freepbx`,
`BSS_ADAPTER_CLASS=FreePBXAdapter`) talks to the FreePBX GraphQL API as a
Machine-to-Machine application (Connectivity → API → Add Application).

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `FREEPBX_API_SERVER` | no | `http://127.0.0.1` | Base URL of FreePBX; `/admin/api/api/token` and `/admin/api/api/gql` are appended |
| `FREEPBX_API_USER` | yes | — | Client ID of the M2M application |
| `FREEPBX_API_SECRET` | yes | — | Client Secret of the M2M application |
| `FREEPBX_SIP_SERVER` | no | `167.172.185.158` | SIP server host handed to the apps (port 5060) — set it for any real deployment |

Users sign in with the extension number and its SIP secret (the extension's
`secret`), not the voicemail PIN, so an extension without voicemail can sign in too
(WT-1931). The user's e-mail is the voicemail e-mail, absent when there is none. The
contact list is every other extension; FreePBX has no search or paging for it, so
`/api/v2/user/contacts` filters and pages the full list in the adapter.

### FreePBX test stand

We run no FreePBX ourselves, so to develop or check the adapter, set up a lab:

1. **FreePBX 17.** Take a clean Debian 12 VM (2 vCPU, 2 GB RAM is enough) and, as root,
   run Sangoma's official installer — it takes 30 minutes or more and logs to
   `/var/log/pbx/freepbx17-install.log`:
   ```bash
   cd /tmp
   wget https://github.com/FreePBX/sng_freepbx_debian_install/raw/master/sng_freepbx_debian_install.sh
   bash sng_freepbx_debian_install.sh
   ```
   Then open `http://<vm-ip>/admin` and create the admin user. Containers exist only from
   third parties (none from Sangoma), so a VM is the supported way.
2. **API module.** Admin → Module Admin: make sure **API** is installed and up to date —
   versions up to 17.0.8 have a command injection in GraphQL (CVE-2026-40520).
3. **Extensions.** Connectivity → Extensions → Add PJSIP extension, e.g. `1001` with
   voicemail enabled and an e-mail on it, and `1002` with voicemail disabled — the two
   cases sign-in and user info must both handle. Note each extension's **Secret**: it is
   the sign-in password.
4. **API application.** Connectivity → API → Applications → Add Application →
   **Machine-to-Machine**, with scopes allowing GraphQL reads of core and voicemail
   (the Scope Visualizer tab composes them, e.g. `gql:core`). Copy the Client ID and
   Client Secret.
5. **Firewall.** If the FreePBX firewall is on, add the adapter host to Connectivity →
   Firewall → Networks as Trusted.
6. **Adapter.** Build and run it against the lab:
   ```bash
   docker build -t adapter .
   docker run --rm -p 8080:8080 \
     -e BSS_ADAPTER_MODULE=bss.adapters.freepbx -e BSS_ADAPTER_CLASS=FreePBXAdapter \
     -e FREEPBX_API_SERVER=http://<vm-ip> -e FREEPBX_SIP_SERVER=<vm-ip> \
     -e FREEPBX_API_USER=<client id> -e FREEPBX_API_SECRET=<client secret> \
     adapter
   ```
7. **Check.** Sign in, then read the user and the contacts with the returned token:
   ```bash
   curl -s -X POST localhost:8080/api/v1/session -H 'Content-Type: application/json' \
     -d '{"login": "1001", "password": "<secret of 1001>"}'
   curl -s localhost:8080/api/v1/user -H 'Authorization: Bearer <access_token>'
   curl -s localhost:8080/api/v2/user/contacts -H 'Authorization: Bearer <access_token>'
   ```

## NetSapiens adapter settings

The NetSapiens adapter (`BSS_ADAPTER_MODULE=bss.adapters.netsapiens`,
`BSS_ADAPTER_CLASS=NetsapiensAdapter`) talks to the NetSapiens API v2 of each domain
with that domain's API key. Users are `<extension>@<domain>`.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `NETSAPIENS_CLIENTS` | yes¹ | — | JSON list, one entry per domain: `domain`, `api_server` (e.g. `https://ns-api.com`), `api_key`, `device_filter`, `mobile_device_filter`, `default_sip_outbound_proxy`, `default_sip_port`; `client_id` / `client_secret` only for the password sign-in; `api_version` (`v2`, default, or `v1`); `service_username` / `service_password` (API v1, optional); `create_device` (`false`); `domain_suffix` (API v1 entry `*` only). An API v1 entry with `domain` `*` serves every domain ending with its `domain_suffix` |
| `NETSAPIENS_CLIENTS_FIRESTORE` | yes¹ | — | Firestore collection holding the same entries, instead of `NETSAPIENS_CLIENTS` |
| `SECRET_KEY_BASE` | yes | — | Signs the refresh tokens of the sessions. Without it a session ends when its NetSapiens token expires (4 hours), and changing it signs everyone out at their next refresh |
| `SESSIONS_REFRESH_EXPIRATION` | no | `8760` | Hours a refresh token stays valid; each refresh issues a new one |
| `NETSAPIENS_SSO_SECRET` | no | — | Shared HS256 key of the customer's SaaS. When set, users sign in with a token the SaaS signs (`autoProvision`) |
| `NETSAPIENS_SSO_ISSUER` | no | — | Expected `iss` of the SaaS tokens; not checked when empty |
| `NETSAPIENS_SSO_AUDIENCE` | no | `portadialer` | Expected `aud` of the SaaS tokens |
| `NETSAPIENS_SSO_SIGNUP` | no | `false` | `true` also advertises `signup`: the mobile app's embedded sign-in page posts the token as `sso_token`. The web dialer shows a sign-up tab for this capability, so keep it off for web-only setups |
| `NETSAPIENS_TAB_TOKEN_SECRET` | no | the SSO secret | HS256 key of the tokens for the customer's pages shown as app tabs (`external-page-access-token`, `customMethods`) |
| `NETSAPIENS_TAB_TOKEN_ISSUER` | no | `portadialer` | `iss` of the tab tokens |
| `NETSAPIENS_TAB_TOKEN_AUDIENCE` | no | the SSO issuer | `aud` of the tab tokens |
| `NETSAPIENS_TAB_TOKEN_TTL` | no | `600` | Lifetime of a tab token, seconds; the app asks for a new one when it expires |
| `NETSAPIENS_ACCESS_TOKEN_TTL` | no | `3600` | API v1 only: lifetime of the access token the adapter signs, seconds |

¹ One of the two.

**Sign-in.** With `client_id` / `client_secret` (an OAuth client of the domain) users can
sign in with their NetSapiens password. Without them the password sign-in is refused,
since NetSapiens cannot check the password. The usual set-up is a token from the
customer's SaaS: a JWT (HS256) with `sub` = `<extension>@<domain>`, a short `exp` and a
unique `jti`; each `jti` is accepted once. It comes as `config_token` of
`/session/auto-provision` (deeplink, QR code, web dialer widget) or as `sso_token` of
the sign-up request (embedded sign-in page of the mobile app). After that the adapter
acts for the user with a delegated token (`POST /ns-api/v2/jwt`, with the domain API key),
so the user's NetSapiens password is never needed. On API v1 the token may also carry the
user's own NetSapiens tokens (`ns_refresh_token`; `ns_access_token` is accepted and not
needed): see *API v1* below.

**Sessions** keep no state in the adapter, as with PortaSwitch, so the adapter restarts
and runs as several replicas without signing anyone out, and needs no Firestore. The
access token Core gets is the user's NetSapiens token (from the password sign-in or a
delegated one). On each request NetSapiens says whose token it is
(`GET /ns-api/v2/domains/~/users/~`), and the answer is cached for two minutes; the
token's own claims are only used to pick the API server and to see that it expired.
NetSapiens refreshes a token only with an OAuth client, and a delegated one not at all, so
the refresh token is signed by the adapter (`SECRET_KEY_BASE`): a refresh mints a new
delegated token with the domain API key, which NetSapiens refuses for a user who no longer
exists. Signing out forgets the token in the adapter; NetSapiens ends it at its expiry.

**API v1.** NetSapiens systems older than v44 (e.g. 42.x) have no API v2. With
`api_version` `v1` the adapter reaches them through API v1 (`POST /ns-api/` with form
fields `object` / `action`) and maps the answers to what it reads from API v2, so every
feature works the same way (`bss/adapters/netsapiens_v1.py`). The differences:

- *Credential.* A user signed in with its password acts with its own NetSapiens token
  (the OAuth password grant, `/ns-api/oauth2/token/`, with `client_id` / `client_secret`),
  so users of every domain of the client's reseller work with no other credential, and
  every request of a signed-in user goes with that token only: the user sees what
  NetSapiens lets its scope see. A user of Office Manager scope reads its whole domain. A
  Basic or Simple User may read only what is its own (its devices, calls, recordings,
  voicemail, its call queue agent rows) and its domain's DIDs, and gets its own view: its
  colleagues from its contacts (`contact read` with `includeDomain`), their registration
  state from the contacts' presence, and only its own call queue rows (as an agent
  itself, not through a device; the queue's name is its id, the totals count its own
  row). The entry's admin credential - the `api_key`, or a service account
  (`service_username` / `service_password` of a user of Office Manager scope, one domain,
  or Reseller scope, with `domain` `*` and `domain_suffix`, e.g. `.1234.service`, the
  reseller's domains) - acts only for a user signed in with a token (SSO) that carries no
  NetSapiens token of the user. With no admin credential at all (a system before
  NetSapiens 44 has no API key), the sign-in token carries the user's own NetSapiens refresh
  token in `ns_refresh_token`, issued by the entry's OAuth client (NetSapiens refreshes a
  token only through the client that issued it). The adapter exchanges it at once with the
  refresh grant, which tells when the token ends and whose it is: a token of a user other
  than `sub` (when the answer names one), a refused refresh token or a locked or disabled
  user refuses the sign-in (`401 invalid_token`). From then on the session is the one of a
  password sign-in. NetSapiens may replace a refresh token once it is used, so the token
  issuer gives a pair of its own for each sign-in, not one it keeps using itself. The adapter signs the service account in with the password grant, refreshes
  its token before it ends, and signs in again when NetSapiens drops it, at most once per
  10 s so a burst of refusals is not a burst of sign-ins. The OAuth client can sign in
  users of other domains too: only users of the entry's domains are accepted, and of the
  service account's reseller (`territory`) when it is known.
- *Sessions.* API v1 tokens are opaque, so the access token Core gets is signed by the
  adapter (`SECRET_KEY_BASE`, required), valid for `NETSAPIENS_ACCESS_TOKEN_TTL` and at
  most until a minute before the user's NetSapiens token ends. It carries that token, and
  the refresh token carries the NetSapiens refresh token, both encrypted with a key derived
  from `SECRET_KEY_BASE`: the adapter keeps no session state, a restart or another replica
  goes on with them. A refresh gets a new NetSapiens token with the refresh grant (a
  refused one ends the session) and checks that the user's `account_status` is not a
  locked or disabled one; a session without a NetSapiens token (SSO, or from an adapter
  before this) is confirmed with the service account. When NetSapiens refuses the user's
  token before its end, the request answers `401 access_token_expired`, so Core refreshes
  the session. Users of some systems sign in with a short domain (`101@ACME01`)
  while NetSapiens knows them by the full one (`ACME01.1234.service`): the adapter
  keeps the full one, from the token or from the one entry whose domain the short one
  starts. With an entry `*`, a password sign-in with a short domain is checked by
  NetSapiens through that entry's OAuth client and accepted only when the full domain of
  the token ends with `domain_suffix`; a token sign-in (SSO) needs the full domain there.
  On API v2 domains match exactly.
- *Rate limits.* NetSapiens limits requests per OAuth client (90 per minute, 2700 per hour
  on one system). A 429 is retried twice after the wait NetSapiens asks for (5 s at most);
  on API v2 for the requests made with the API key. On v1 the domain's users, devices and
  DIDs are read once per 30 s for all its users (a Basic or Simple User's own view once per
  30 s for that user). v1 finds a recording only by its call id,
  one request per call, and only for a call of the user's own history: a history page
  looks up 10 calls it does not know yet, the others show their recording on a later
  read; a lookup is kept for two minutes (30 s when none).

**API key.** One per domain (API v2; on API v1 optional, see above). Office Manager scope
limited to the domain is enough, with the models `device, subscriber, contact, cdr, cdr2,
voicemail, audio, recording, phonenumber, oauth`. Write access is used only for voicemail (mark heard, delete). Limit
the key to the adapter's addresses.

**Device.** The app registers as the user's device `<extension><device_filter>`. With
`mobile_device_filter` set, the mobile app (Core's `X-PortaPhone-App-Type` `android`,
`android_hms`, `ios`) registers as `<extension><mobile_device_filter>` instead, and the web
dialer and desktop apps keep `device_filter`. Set it: NetSapiens keeps one registration per
device and sends the calls, and the CANCEL and BYE of a call, only to the latest, so the
mobile app and the web dialer of one user sharing a device take turns getting the calls,
and the one that has a call may never learn it ended. Two apps of the same kind (two
phones) still share a device, as two SNAPmobile phones share `<extension>m`.
With `create_device` the adapter creates a missing device (a random SIP password), which
needs write access to devices; without it the device has to exist.
NetSapiens rings a user's devices only when the device is named `<extension>`,
`<extension>` plus one letter (`1001a`) or one of its own suffixes (`1001wp`): a device
named `1001wt` registers but never gets an incoming call. Use one letter for each, for
example `w` for `device_filter` and `p` for `mobile_device_filter`, and none of
NetSapiens' own (`m` is SNAPmobile's).

**Numbers.** The user's main number is the first DID routed to the user in
`/phonenumbers` (E.164), else the extension; Core finds users by it, for example for
`/user/notifications`. A DID routed "to user" without the domain as its host goes
straight to voicemail on NetSapiens. Contacts carry their DIDs the same way (the first as the main
number), so a colleague who calls from a DID is found among them; on a domain whose DIDs are
routed that way, calling a contact's main number reaches the colleague's voicemail, while the
extension, which contacts still carry, rings them. In the call history, an
incoming call the user's own mailbox took (`VMail`, or `SpeakAccount` when the caller hung
up during the greeting) is missed, timed from when it started ringing; the "X" NetSapiens
puts in front of the user a call was transferred to is dropped from the number.

**Voicemail** stays on NetSapiens: the `new` folder is unheard, `save` is heard; marking a
message heard moves it to `save` and cannot be undone; deleting moves it to NetSapiens'
trash. **Call recordings** are looked up by call ID for the answered calls of a history
page. NetSapiens stores them as GSM 6.10 WAV, which browsers cannot play; the adapter
re-encodes them to PCM WAV with `sox`, installed in the image. A recording is not
available for a minute or two after the call. Forwarding a voicemail to a colleague is
NetSapiens' own: the adapter advertises `voicemailForwardAdaptee`, Core hands the forward to
`POST /user/voicemails/{id}/forward`, and the message lands as a new one in the recipient's
mailbox, on every device and in the NetSapiens portal. NetSapiens forwards only a saved
message, so forwarding an unheard one marks it heard. NetSapiens answers a full mailbox and
an unknown recipient alike (507 "Insufficient storage"), so the adapter looks the recipient
up first: an unknown one is `recipient_not_found`, a full mailbox `recipient_mailbox_full`. Without voicemail, or with the forward
switched off, the adaptee forward goes too. Where Core keeps its own mp3 copy instead (an
older Core), NetSapiens serves only WAV and the adapter makes the mp3 with `sox`. A heard
message cannot be made unheard again on NetSapiens: the adapter refuses that with 422.

**Capabilities.** Besides the PBX-backed ones (history, contacts, voicemail, recordings)
the adapter advertises the features Core provides on its own: chat
(`internalMessaging`), notifications and their push (`notifications`,
`notificationsPush`, without which Core sends no push for a notification posted by a
third party), presence between the apps (`directPresence`), conference, conversation
mute, session auto-termination and voicemail trash/forward. Core also subscribes to the
PBX over SIP for line state (`sipDialogs`, BLF) and for the voicemail indicator
(`sipMwi`); NetSapiens answers both. `sipPresence` is not offered: NetSapiens refuses a
presence PUBLISH (403). Each one can be switched off with the usual
`CAPABILITIES_<NAME>=false` (e.g. `CAPABILITIES_SIP_DIALOGS`). The sign-in capabilities
follow the settings above. Not supported: OTP sign-in, SMS, transcription.

**Call queues** (`callCenter`, on by default) list the NetSapiens call queues the user is
an agent of, as the user itself (`1001@domain`) or through one of its devices
(`sip:1001a@domain`), with the agents logged in and the callers waiting. An agent whose
availability is `automatic` (or `offnet-automatic`) is logged in; `manual` is logged out,
though NetSapiens may still offer it a single call, and so is `disabled`. Logging in or
out changes every agent entry of the user in the queue, or with "all queues" one request
per entry. NetSapiens applies the change a second or two after it accepted it, so the
answer, and every read of the list until NetSapiens shows the change (10 s at most), give
the state asked for. The queues and agents of a domain are read once every 5 s for all its
users, one read at a time, as the apps poll the list while its screen is open. A user who
is not an agent gets an empty list, which hides the screen; so does a domain key that may
not read the queues (logged). When the user's devices cannot be read, the list shows the
queues of the user itself and a change is refused.

## Outbound connection pool (PortaSwitch)

Every PortaSwitch call goes through one process-wide `httpx.AsyncClient` per TLS-verify
setting, shared by the admin and the account realm. Its pool is the real per-pod ceiling
on concurrent requests toward the switch.

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_MAX_CONNECTIONS` | `100` | How many connections to the switch a pod may hold at once. Raise it for a large or dedicated switch and high per-instance concurrency; lower it to protect a small or shared one. Requests in flight are capped just below this, so a checkout never has to queue |
| `PORTASWITCH_MAX_KEEPALIVE_CONNECTIONS` | unset — as many as the pool holds | How many of those connections may sit idle waiting to be reused. Set it only to cap idle sockets deliberately; a blank or non-positive value means unset |

**Leave the keep-alive limit unset unless you have a reason not to** (WT-1973). The
adapter talks to a single switch, so a connection it closes after a response is a TCP+TLS
handshake it pays again on the next call. httpx's own default of 20 is meant for a client
spread over many hosts, and it behaves worse than it reads: the underlying pool charges
*busy* connections against the keep-alive budget, closing an idle connection whenever the
pool's **total** count exceeds the limit. With a pool of 100 and a limit of 20, every
connection was therefore closed the moment it answered, as soon as more than 20 were open
at all — and one `/user/contacts` request against a large hierarchy opens ten at a time.
At the reporting installation that reached ~120 new connections per second to a single
IP:port, which exhausted the egress NAT's source ports and started failing calls to
PortaBilling.

Leaving it unset does not raise peak concurrency — that is `PORTASWITCH_MAX_CONNECTIONS`
— it only lets a connection be reused instead of reopened. Steady-state port usage drops,
because each closed connection otherwise holds a source port in `TIME_WAIT` for a minute
afterwards. The trade-off is that the switch sees up to `PORTASWITCH_MAX_CONNECTIONS`
idle sockets per pod; a connection idle for more than five seconds is never reused anyway.

## Standby site certificate verification (PortaSwitch)

With disaster-recovery failover configured (`PORTASWITCH_ADMIN_API_URL_STANDBY` and
`PORTASWITCH_ACCOUNT_API_URL_STANDBY`), the standby site's HTTPS certificate is checked
on its own switch.

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_VERIFY_HTTPS_STANDBY` | unset — follows `PORTASWITCH_VERIFY_HTTPS` | Whether to verify the standby site's HTTPS certificate |

A standby is usually reached by IP while its certificate names the main site's domain,
so it fails a check the main site passes. Setting this to `false` lets failover work
without turning verification off for the main site too — but the admin credentials and
subscribers' tokens then go to a site whose identity is not checked. The proper fix is a
domain name for the standby that resolves to it and is covered by its certificate (a
wildcard certificate for the main domain often already covers one); use that in the
standby URLs and leave verification on.

## Call recording transcription (PortaSwitch)

`GET /user/recordings/{recording_id}/transcription` returns what PortaBilling's
`CDR/get_transcription` produced, with its own content type and no wrapper: a JSON
document, plain text (`?format=text`), or an archive when the call was recorded as
several files. `?check_only=true` reports presence without the body, for polling a call
that is recorded but not transcribed yet.

`recording_id` is the value `GET /user/history` returned, the same one the recording
download takes — but that value changed shape with this feature. PortaBilling keys the
two halves differently: the audio by `i_xdr` (`CDR/get_call_recording`), the transcript
by `call_recording_id`, which is the xDR's `h323_conf_id`. **No API method in any realm
maps one to the other** — there is no xDR-by-id method and no `i_xdr` filter on any xDR
list — and both keys are visible only while serving the call history. So `recording_id`
now carries both, base64url-encoded because `h323_conf_id` contains spaces and Core
interpolates the value into a URL path unescaped.

An id a client stored before the upgrade is a bare number. It still downloads the
audio; asking it for a transcript answers `404`, and re-reading the call history yields
an id that works.

An id of another account's call answers `403 forbidden_account_access` on both the
download and the transcript (WT-2046), so a client polling for a transcript stops.

## Public recording links (PortaSwitch)

For a CRM that saves a call's recording and transcript as links in a ticket, opened by
anyone who can see the ticket, with no WebTrit session (WT-1993).

- `GET /user/recordings/{recording_id}/link?ttl=<seconds>` (the agent's session) returns
  `{"link_id": "...", "transcription": true}`. Without `ttl` the link never expires; at
  most ten years. The adapter first asks PortaBilling for both halves of the recording
  with the agent's own token, so another account's `recording_id` answers `403`. A
  transcript key PortaBilling does not recognise is left out of the link
  (`"transcription": false`) rather than trusted.
- `GET /public/recordings/{link_id}` and `GET /public/recordings/{link_id}/transcription`
  (no session; `format` and `check_only` as above) are served with the **admin** token,
  so they keep working after the agent signs out. An unknown or altered link, or a
  recording deleted in PortaBilling since, answers `404 recording_link_not_found`; a
  transcript not produced (yet) `404 transcription_not_found`; an expired link `410`.

`link_id` is the recording's `i_xdr` and `call_recording_id` plus the expiry, signed with
an HMAC keyed by **`SECRET_KEY_BASE`** and the host of `PORTASWITCH_ADMIN_API_URL`,
and about 90 characters long. Nothing is stored: a single link cannot be revoked, and
changing either voids every link already handed out — keep it stable across upgrades and identical on every replica. Without it
these endpoints answer `501`. Needs `CAPABILITIES_RECORDINGS` (and
`CAPABILITIES_TRANSCRIPTION` for the transcript).

## Contacts cache (PortaSwitch)

With `PORTASWITCH_CONTACTS_CACHE_TTL` above 0 the adapter keeps each customer's account list
for contacts in memory. What follows from that cache being in the memory of one process:

- **Each replica has its own.** Nothing is shared between adapter processes: every replica
  reads, refreshes and keeps warm its own copy, so the requests the cache sends to PortaBilling
  multiply by the number of replicas.
- **Replicas can answer from lists read at different times**, up to 10 times the TTL apart.
  Two pages of one contact list, or the same request sent twice, can come from different lists
  when they reach different replicas. One replica can do the same when a refresh lands between
  two page requests; more replicas make it more likely.
- **What the cache sends, per replica.** A list older than the TTL is re-read behind the request
  that finds it: one request per office, more for an office of over 1000 accounts, 10 at a time.
  For a hierarchy of 416 offices in use, with a TTL of 60 s, that is 416 requests about once a
  minute. A hierarchy that is kept warm and gets no request is re-read every 9 TTLs for an hour
  after the last one: 416 requests per 9 minutes, about 0.8 a second on average.

## Call history date range (PortaSwitch)

`GET /user/history` takes optional `time_from` / `time_to` query parameters and forwards
them to PortaBilling's `Account/get_xdr_list` as `from_date` / `to_date`. That method
requires both bounds, so a range is always sent — the only question is what it is when the
client did not ask for one.

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_CALL_HISTORY_DEFAULT_WINDOW_HOURS` | `24` | How far back to look when the client sends no `time_from`. `0` restores the previous `1970-01-01` → `9000-01-01` pair exactly. A value above a century is clamped as a sanity bound — such a window already reaches past the `1970-01-01` floor |

Only the bounds the client omitted are filled in:

- neither given — the last `…_WINDOW_HOURS` up to now;
- `time_from` only — from there up to now, however old `time_from` is;
- `time_to` only — the window measured back from `time_to`;
- both given — passed through untouched.

**The window is a default, not a cap.** A client that asks for a range gets that range,
however wide, so older records stay reachable — it just has to ask, which is how
PortaBilling's own admin and self-care portals behave (they default to the last 24 hours
and let the user widen it). The one bound worth noting is `time_to` on its own: it no
longer means "everything up to then" but "the window ending then", so a client that wants
the older history has to send `time_from` as well.

Both bounds are sent as naive UTC, which is what the PortaBilling API expects — its
reference states that datetime attributes are received in UTC unless a method says
otherwise, and `get_xdr_list` does not. An account's `time_zone_name` affects how its
self-care interface displays a time, not how the API reads one.

Why this matters (WT-1932): PortaBilling partitions `CDR_ACCOUNTS` by week on `bill_time`,
the field `from_date` / `to_date` filter. At the reporting installation each non-empty
partition held ~9-10M rows across ~30 partitions, so the old `1970-01-01` → `9000-01-01`
default made the switch process every partition to return 40 rows — twice, because
`get_total => 1` counts the same range — and that repeatedly took its web services down.

Note that `from_date` / `to_date` filter on `bill_time` while the response reports
`connect_time`, so calls right at a window edge can fall on the other side of it than the
displayed timestamp suggests.

## Add-on restricted sign-in (PortaSwitch)

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_ALLOWED_ADDONS` | empty — no restriction | Names of PortaBilling add-on products, any one of which lets an account sign in. Several are separated by `;` |

While the list is empty the gate is off. Once it is set, both sign-in methods —
login/password and OTP — read the account's `assigned_addons` and answer
`403 addon_required` unless at least one allowed add-on is assigned.

Add-ons are assigned to the **master** account: an alias row carries none of its own, and
`Account/get_account_info(id=<alias>)` answers with that alias row, not the master's. Both
paths therefore resolve `i_master_account` first and check the master's add-ons, so signing
in with an alias number is allowed exactly when signing in with the master's own id would
be (WT-1926).

The gate is a sign-in check only — an established session outlives the removal of the
add-on until its token expires.

## Accounts without a SIP password (PortaSwitch)

PortaBilling leaves an empty SIP password out of the account record. For such an account
`GET /user` answers `403 sip_credentials_missing` instead of SIP credentials, and sign-in
with `PORTASWITCH_SIGNIN_CREDENTIALS=sip` is refused with `401 incorrect_credentials`
(WT-2196). An account with no self-care login cannot open an account session, so its
sign-in (password or OTP) answers `422 self_care_login_missing`.

## OTP sign-in by email (PortaSwitch)

`POST /session/otp-create` takes the account's email as well as its id (WT-2212), and
`GET /system-info` advertises both as `otp_login_identifiers`, so the apps ask for a phone
number or an email. The identifier is looked up as an account id first, as before, so an
account whose id is itself an address still signs in by id. Only when no account has that
id, and the identifier looks like an address (one `@`, a dot in the domain, no `%`), are
the open accounts searched by their email field — across every customer the admin user
can see.

Exactly one account must have the address as its whole email field (WT-2279). A field
that lists several addresses (`a@x.com, b@x.com`) or holds a name (`John <a@x.com>`) does
not match. Case is ignored as far as the PortaBilling database ignores it, which its
default collations do. With none the answer is `404`, with several `422
ambiguous_user_ref`, and no code is sent either way; at 10 000 matching rows or more the
sign-in is refused with the same `422` rather than decided on part of the list. No
account is ever created.

PortaBilling has no index on the account email field, so on a large installation every
lookup reads the whole accounts table and can run past `PORTASWITCH_API_TIMEOUT`. The
search sends the address without wildcards so that an index, once added, serves it.

Review accounts listed in `OTP_IGNORE_ACCOUNTS` should keep signing in by id. That list
is compared with what the user typed, and an email is not unique in PortaBilling: once
the review account is closed, an email entry would let any other account holding that
address in without a valid code.

## OTP code by SMS (PortaSwitch)

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_OTP_DELIVERY_CHANNELS` | `email` | How the OTP sign-in code is sent: `sms`, `email`, or both in the order to try them, separated by `;`. An unknown name fails start-up; an empty value means the default |

The code goes by the first channel PortaBilling can reach the account on (WT-2443).
PortaBilling sends an SMS to the account's **Alt. phone** (Account → Personal → General
info → Address info; `phone2` in the API) and an email to the account's email. With `sms;email` an
account that has an Alt. phone gets an SMS and one without gets an email; with a single
channel an account without that recipient is refused. A channel is passed over only when
PortaBilling refuses it for a missing recipient (`Server.AccessControl.empty_rec_phone_num`,
`Server.AccessControl.empty_rec_and_bcc`), and a refused try leaves no code behind. Any
other error ends the request. When no channel can reach the account the answer is `422
delivery_channel_unspecified`.

`otp-create` answers with the channel used as `delivery_channel`, and the apps word the
code screen by it. `delivery_from` is the environment's notification email for an email and
empty for an SMS. Switch an instance to `sms` only once its apps show the SMS wording: an
older app tells the user to look in their email.

What the switch needs for SMS, none of which the adapter can check:

- The environment sends SMS notifications: Configurator, `Notifications.SendSmsVia` is
  `IMGate` (a SIP MESSAGE through PortaSIP, routed like any message to an SMS vendor
  connection) or `iPaaS`, and `Notifications.SendSmsFromPhone` holds the sender number.
  Any SMS notification of PortaBilling shows whether it works.
- The Alt. phone is in the format the SMS route takes, usually international digits.
- The text is PortaBilling's one-time password notification template, translated there.

PortaBilling answers success once the SMS is handed to PortaSIP, so an SMS lost on the way
is not seen here, and the user's only remedy is to ask for a new code. Nothing limits how
many codes are requested, and each SMS is paid for: the recipient is always the account's
own Alt. phone, but a script requesting codes for many account ids costs the operator.

Accounts in `OTP_IGNORE_ACCOUNTS` (app store review accounts) still have a code sent: only
its check is skipped. With `sms` as the only channel such an account needs an Alt. phone, or
it is refused with `422 delivery_channel_unspecified`, and every review sign-in costs an SMS.
`sms;email` lets a review account without an Alt. phone keep getting its code by email.

## Device and session limits (PortaSwitch)

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_DEFAULT_ACCOUNT_MAX_DEVICES` | unset — no limit | Devices an account may have signed in at once, when its `portaphone_max_devices` custom field is not set. `0` means no limit |
| `PORTASWITCH_DEFAULT_ACCOUNT_MAX_DEVICE_SWITCHES` | unset — no limit | The same for `portaphone_max_device_switches` |
| `PORTASWITCH_DEVICE_LIMITS_CACHE_TTL` | `60` | Seconds to reuse the custom fields read for an account, and separately for a customer, before reading them again. `0` reads them on every sign-in; a blank value means the default |

Every sign-in that returns a session — login/password, OTP and sign-up, not a session
refresh — adds `customer_id` (the account's `i_customer`) and four limits that Core
enforces: `account_max_devices`, `account_max_device_switches`, `customer_max_devices`
and `customer_max_device_switches` (WT-2005). They are read from the PortaBilling custom
fields `portaphone_max_devices` and `portaphone_max_device_switches` of the **master**
account and of its customer. An account field that is missing or blank falls back to the
default above; a customer field has no default. `null` means no limit, and so does `0`,
whether set on the account, the customer or as a default (an account's own `0` still
overrides the default). A value that is not
a non-negative whole number is ignored with a warning; a default that is not one stops
the adapter from starting.

A failed read never blocks the sign-in. It is logged as a warning and its fields count as
unset — the account limits take the defaults above, the customer limits stay `null` —
while whatever the other read returned is still used. A failed read is not cached.

A limit changed in PortaBilling takes effect within `PORTASWITCH_DEVICE_LIMITS_CACHE_TTL`.

## CRM of the company (PortaSwitch)

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_CRM_HOST_CUSTOM_FIELD` | empty — not read | Name of the PortaBilling customer custom field that holds the address of the company's CRM, for example `acme.zendesk.com`. The Add-on Mart deployment sets `CRM host` when the Zendesk integration is on. Empty, nothing is read and `crm` is `null` |

The user info (`GET /user`) carries `crm`, the CRM of the user's company, which Core
connects the user's dialer to (WT-2109). The address is read from the custom field of the
account's customer; a branch office whose field is blank takes its main office's address.

- `{"host": "acme.zendesk.com"}` — the company's CRM, as entered in the field;
- `{"host": null}` — the company has none (the field is missing or blank);
- `null` — the adapter cannot tell: the lookup is switched off, or the read failed and
  there is no earlier answer for the company. Core then keeps what it knew.

The answer is reused for 5 minutes per company, so an address changed in PortaBilling
reaches Core within that time. A read is given 5 seconds, so a switch that does not answer
costs the CRM address and not the whole user info. A failed read is logged as a warning, serves
the last answer for the company, however old, and is not tried again for 30 seconds.

### Call events for CRM call logging (WT-2352)

| Variable | Default | Purpose |
|---|---|---|
| `PORTASWITCH_CRM_EVENTS_SECRET` | empty — off | The key Core sends in `X-WebTrit-Call-Events-Key`. Empty, the routes below answer 404 and no web socket is opened. The Add-on Mart deployment generates it and gives the same value to Core |

A call to a hunt group or a call queue rings several agents, and each agent's dialer used to
log it as missed. Core decides which agent's record to keep from PortaBilling's call state
events, or from its xDRs for a call whose events Core missed, read through these routes:

- `GET /api/v1/crm/call-events/scope?user_id=<i_account>` → `{"company": "main_office:<id>"}`,
  or `"customer:<id>"` outside an office hierarchy. Read from the switch on every call, with
  no fallback: a wrong answer would split a company between two subscriptions.
- `GET /api/v1/crm/call-events/stream?company=<company>` → NDJSON: one `subscribed` line,
  then an `event` line per change of a leg of a call that rang a hunt group, and a `ping`
  every 15 s. 503 when PortaBilling refuses the subscription, 422 for an unknown company.
- `GET /api/v1/crm/call-events/xdrs?company=<company>&call_id=<id>&...&since=<time>` →
  `{"legs": [...], "groups": [...], "members": {...}}`: the billed legs of a call whose events
  Core missed (its stream was down), each with `call_id`, the `account_id` that took it, the
  `callee` number, whether a person took it (`answered`) and `connected_at`; the ids of the
  company's hunt groups; per group, the accounts it rings and whether a call queue is attached
  (`queue`). Read with `Customer.get_customer_xdrs` and `Customer.get_huntgroup_list`. 422 for
  more than 4 Call-IDs, a call older than 2 days or an unknown company.

The events come over PortaBilling's web socket (`wss://<admin API host>/ws`, the transport of
its own web interface), logged in with `PORTASWITCH_ADMIN_API_LOGIN` /
`PORTASWITCH_ADMIN_API_TOKEN` and subscribed with `CallControl.enable_api_notifications` - for
the main office in a hierarchy, since a branch is refused by its own `i_customer`. The admin
user needs access to Call Control, and to the customers' xDRs and hunt groups for the
fallback: refused those, the route answers 500, and Core holds the calls of a gap for an hour
before each agent writes their own. One socket per company per process serves every stream
open on it; with disaster-recovery failover it goes to the active site. When the socket
closes, every stream on it ends and Core reconnects.

A stream ends only when Core or the socket closes it, so the server stops with
`--timeout-graceful-shutdown` (`REQUEST_DEADLINE` + 5 s, in `start-web-server.sh`): uvicorn
cancels what is still open once every ordinary request is past its deadline.

## Causes of refusing a call (PortaSwitch)

| Variable | Default | Purpose |
|---|---|---|
| `CAPABILITIES_CALL_REFUSAL_CAUSES` | `true` | Advertises `callRefusalCauses` and serves `GET /user/call-refusal-causes`. Set to `0`, the route answers 501 |
| `PORTASWITCH_CALL_REFUSAL_POLICY_CACHE_TTL` | `300` | Seconds to reuse which Voice calls service policy an account has. `0` reads it on every request; a blank value means the default |
| `PORTASWITCH_CALL_REFUSAL_CAUSES_CACHE_TTL` | `300` | Seconds to reuse the code -> cause list of a service policy. `0` reads it on every request; a blank value means the default |

PortaSIP answers every outgoing call PortaBilling refuses with 403, whatever the reason.
An operator can give each reason its own SIP code in the account's Voice calls service
policy (the "Response codes" tab, attribute `sip.response_code_overrides`). The route
tells Core which code stands for which reason for the signed-in user:

```json
{"items": [{"code": 402, "cause": "payment_required"}, {"code": 499, "cause": "destination_not_covered"}]}
```

| Cause | PortaBilling explanation ids |
|---|---|
| `destination_not_covered` | `cld_blocked` |
| `payment_required` | `zero_balance`, `insufficient_balance`, `credit_limit`, `funds_locked`, `spend_limit_exceeded` |

The table lives in one place, `CALL_REFUSAL_CAUSE_EXPLANATIONS` in
`app/bss/adapters/portaswitch/serializer.py`; any other id has no cause.

- A code is listed at most once, and only when it can mean one cause. A code the policy
  gives to ids of different causes, or to an id with a cause and an id without one, is
  left out.
- A code a call also ends with for reasons that are not billing ones is never listed:
  403, which PortaSIP answers for every reason the policy does not override, and the codes
  of an ordinary call outcome - 404, 408, 410, 480, 484, 486, 487, 488, 500, 502, 503,
  504, 600, 603, 604, 606, 607, 608 (`CALL_OUTCOME_CODES` in `serializer.py`). Core adds
  the cause to every refused call with a listed code, so giving one of these to a billing
  reason would make an ordinary failed call - a callee offline, busy or not answering -
  say "not enough funds". Give each billing reason a code of its own, such as 402 for the
  funds reasons and 499 for a number with no rate.
- Set the codes in the policy only once the app that shows the cause is out: an older
  build shows no message for a refused call whose code is not 403.
- A rule that cannot be read, or whose code is outside 400-699, is skipped. PortaBilling
  itself stores only a whole number between 400 and 699.
- `{"items": []}` means there is nothing to tell: the account has no Voice calls service
  policy, or the policy overrides no code that means one cause.

The account is the one the session was confirmed for when it was validated, with no
request of its own. Two reads
through the admin realm stand behind the answer: the account's service features, for
the policy in effect, and the policy itself. Each is reused for its own time,
`PORTASWITCH_CALL_REFUSAL_POLICY_CACHE_TTL` per account and
`PORTASWITCH_CALL_REFUSAL_CAUSES_CACHE_TTL` per policy (5 minutes each by default), so
one policy read serves every account it is assigned to. A policy assigned to an account
in PortaBilling reaches Core within the first, a code changed inside a policy within the
second. Where that has to be immediate - a test stand that changes the policy right
before a call - set both to `0`. A value that is not a non-negative whole number fails
start-up. A read is given 5 seconds. A failed
read is logged as a warning, serves the last answer while it is at most an hour old, and
is not tried again for 30 seconds; with no answer that young the route answers 500
`external_api_issue`
instead of an empty list, so that Core does not keep "no mapping" by mistake. Requests
for one account, or one policy, that arrive while it is being read wait for that one
read. The caches are per process: workers and replicas do not share them. The admin
account needs read access to `Account/get_account_info` and
`ServicePolicy/get_service_policy_info`.
