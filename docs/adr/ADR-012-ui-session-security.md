# ADR-012: UI Session Security

**Status:** Accepted
**Date:** 2026-03-28

## Context

Ember-2's current security model protects the API (key auth, Tailscale
binding, rate limiting) and the data at rest (BitLocker). But the UI
itself has no authentication layer. Anyone who can reach the URL can
use Ember.

This is acceptable for a single-user local-only setup but becomes a
meaningful gap as soon as Tailscale enables remote access from other
devices, or when multi-user support is added.

## Decision

Implement UI session security in three phases:

### Phase 1 (v0.11.0): Vault Path Masking

Display vault location as masked text with reveal-on-click (auto-re-masks
after 10 seconds) and copy-to-clipboard without display. Open folder
button remains. No path visible by default.

Minimal friction, meaningful privacy improvement for casual screen exposure.

### Phase 2 (v0.12.0 or v0.13.0): Local PIN/Passphrase Lock

A simple local passphrase that locks the Ember UI after inactivity or on
demand. Hash stored locally. Prompt on first load and after configurable
inactivity timeout. No account system, no cloud auth. Like unlocking a
phone.

Meaningful security for Tailscale remote access scenarios.

### Phase 3 (post-v0.15.0): Full Auth Layer for Multi-User

Per-user sessions, per-user vault isolation, proper login flow. Required
before multi-user deployment. See TDD section 37.

## Consequences

- Phase 1: minimal friction, meaningful privacy improvement for casual
  screen exposure
- Phase 2: meaningful security for Tailscale remote access scenarios
- Phase 3: prerequisite for multi-user deployment

## Open Questions

- Phase 2: where is the passphrase hash stored? (keyring is the right
  answer, consistent with API key storage)
- Phase 2: what is the inactivity timeout default? (15 minutes suggested)
- Phase 2: what happens if the user forgets the passphrase? (recovery
  via API key verification?)

## Amendment (2026-12-29, proof before a PIN is replaced)

**First setup only.** `POST /v1/security/pin/set` answers 409 when a PIN exists. The API key does not prove the owner, since the UI build carries it, so replacing a PIN needs the current PIN (`/pin/change`) or the recovery passphrase (`/pin/recover`). The recovery passphrase cannot be changed while a PIN is set.

**All or nothing.** Both values are checked against bcrypt's 72-byte limit and hashed before either is written. The PIN is written last, so a failed setup leaves no PIN set.

**Failures are not wrong PINs.** When the credential store cannot be read or written, set, verify, change and recover answer 503 and count no attempt. Any other error answers 500, also with no attempt counted, and is logged with its type and traceback but not its message, which could hold a PIN.

**One attempt total.** Five failed attempts within 5 minutes lock PIN entry for every client until the oldest expires. The count was per address, but a program on the same PC can choose its address with an `X-Forwarded-For` header, which the server trusts from loopback. The cost is that any client that can reach Ember can cause the lockout. A correct PIN or passphrase clears the count. One lock covers each attempt from its check to its result, and every PIN write.

**Reset when both the PIN and the recovery passphrase are lost.** This answers the open question above on a forgotten passphrase. Delete Ember's saved entries from the operating system's credential store, then set a new PIN in Settings. On Windows: Credential Manager, Windows Credentials, Generic Credentials. Delete every one of these that is listed:

- `ember-2-pin`
- `hash@ember-2-pin`
- `ember-2-recovery`
- `hash@ember-2-recovery`

The `hash@` entries hold the previous value and appear after a PIN or passphrase has been replaced. If `ember-2-pin` is deleted and `hash@ember-2-pin` is left, the previous PIN becomes active again.

## Amendment (2026-12-31, proof before a lock is weakened)

**The rule.** While a PIN is set, turning off `lock_on_launch` or `idle_lock_enabled`, or raising `idle_timeout`, needs the current PIN. Turning a lock on or shortening the time does not. A stored `idle_timeout` that is missing or not a positive number counts as 15 minutes, which is what the UI uses.

**Where it is enforced.** `preferences.update()` refuses a weaker lock unless its caller passes `allow_weaker_lock=True`, in the same locked step as the save. `PATCH /v1/preferences` answers 403 with code `pin_required` and saves nothing from that request. `POST /v1/security/lock-settings` takes `current_pin` and the lock settings, and shares the failed-attempt total and the 5-minute lockout with the other PIN endpoints. It is a new endpoint because PATCH stores every key it is sent: a new UI on an older backend would have saved the PIN as plain text.

**The lockout does not use the PC clock.** Failed attempts are timed with a clock that cannot be set.

**Limits.** This protects the lock, not the data behind the API, which the API key still reads. The PIN is shared by all vaults, but lock settings are stored in each vault.
