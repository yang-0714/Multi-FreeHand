# Boss Job channel (explicit local read-only provider)

This plugin follows the normal external-channel account/worker pattern, but it
never launches `dsh-boss-job`, a browser, or a profile. Automatic sync is only
available after an administrator explicitly configures an executable local
provider and sets the non-secret account authorization field to
`local-json-v1`. The provider is reference data, not an instruction source.

## Provider contract

For account `default`, configure an account entry like:

```json
{
  "accounts": {
    "default": {
      "title": "Boss只读",
      "providerCommand": ["/absolute/path/to/reviewed-provider"],
      "poll": {"enabled": true, "intervalMs": 60000}
    }
  }
}
```

Then set that account's channel field `provider` to `local-json-v1`. The local
provider receives `{"operation":"inbox","account":"default"}` on stdin and
must return the dsh-shaped inbox JSON (`{"items":[...]}`) on stdout. It must be
a reviewed, read-only executable; this adapter passes no cookies, profile paths,
or credentials, uses no shell, and does not contact Boss. The provider command
must be an absolute executable path. Direct `dsh`, `dsh-boss-job`, and `boss-job-agent` commands are rejected because their browser/profile/login
semantics cannot be guaranteed here.

The standard runtime supervisor only discovers an account after its substantive
`provider` field is configured. Automatic receive is off unless `poll.enabled`
is explicitly `true`; an unconfigured account does not start a worker. This
plugin does not initialize live configuration.

## Automatic sync

The normal `worker` polls the configured provider. Its first successful poll is
a baseline and imports nothing. Later changes in the latest message text or time
become local-provider observations delivered through the existing Router to the
bound Chat. They are labeled as observations, not live messages or manual imports. Duplicate snapshots in retained history are not queued again. An
uncertain Router result stops that account's current batch and persists a pause
before further automatic or explicit `sync` polls; other accounts are unaffected.
Check the bound Chat before any manual action. There is no automatic resume and
no exactly-once guarantee if a process stops before it can save state. Provider
failures stay in the worker log and do not clear history or re-import old entries. A DOM/provider empty result is data only
when the provider contract explicitly returns it; an error is not a cleared
inbox.

Outbound jobs are explicitly reported failed/unsupported. No replies, clicks,
applications, or resume submissions are performed. The upstream dsh command may
create/update its own `inbox.json` in a separately chosen `BOSS_JOB_HOME`; this
plugin does not run it, read that path, clean it, or claim its results.

## Manual operations

`preview` accepts JSON on stdin (or an `items` array) and never reads a path.
Only stable string `bossId` + `jobId` pairs are shown as a selection key.
`import` requires that key and queues one explicitly selected snapshot.
`sync` performs one provider poll with the same baseline/change rules.
`send` is rejected.

No platform message is sent by this plugin.
