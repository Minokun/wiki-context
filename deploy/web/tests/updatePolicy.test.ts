import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  UPDATE_CHECK_INTERVAL_MS,
  UPDATE_MAX_SNOOZE_MS,
  UPDATE_SNOOZE_MS,
  applySkipVersionAction,
  applySnoozeAction,
  compareSemver,
  isServerRestarted,
  markCheckedAt,
  normalizeUpdatePromptState,
  shouldAutoPromptUpdate,
  shouldRunScheduledCheck,
} from "../src/utils/updatePolicy.ts";

describe("updatePolicy anti-nagging and scheduling", () => {
  it("compares semantic version strings regardless of leading v", () => {
    assert.equal(compareSemver("0.7.3", "0.7.2"), 1);
    assert.equal(compareSemver("v0.7.3", "0.7.3"), 0);
    assert.equal(compareSemver("0.7.2", "v0.8.0"), -1);
    assert.equal(compareSemver("0.10.0", "0.7.9"), 1);
  });

  it("enforces the 4-hour scheduled check gate on catch-up triggers", () => {
    const t0 = 1_700_000_000_000;
    assert.equal(shouldRunScheduledCheck(t0, undefined), true);
    assert.equal(shouldRunScheduledCheck(t0, 0), true);
    assert.equal(shouldRunScheduledCheck(t0 + UPDATE_CHECK_INTERVAL_MS - 1, t0), false);
    assert.equal(shouldRunScheduledCheck(t0 + UPDATE_CHECK_INTERVAL_MS, t0), true);
  });

  it("suppresses repeated prompts across 24h snooze, session dismiss, skipped version, and active overlays", () => {
    const now = 1_700_000_000_000;

    // 1. Fresh update -> prompts
    assert.deepEqual(
      shouldAutoPromptUpdate({
        version: "0.7.3",
        currentVersion: "0.7.2",
        nowMs: now,
        state: {},
      }),
      { prompt: true, reason: "ok" },
    );

    // 2. Active overlay -> holds off without losing badge
    assert.deepEqual(
      shouldAutoPromptUpdate({
        version: "0.7.3",
        currentVersion: "0.7.2",
        nowMs: now,
        state: {},
        hasActiveOverlay: true,
      }),
      { prompt: false, reason: "active_overlay" },
    );

    // 3. Session dismiss -> suppresses within session, re-prompts for newer version 0.7.4
    assert.deepEqual(
      shouldAutoPromptUpdate({
        version: "0.7.3",
        currentVersion: "0.7.2",
        nowMs: now,
        state: {},
        sessionDismissedVersion: "0.7.3",
      }),
      { prompt: false, reason: "session_dismissed" },
    );
    assert.deepEqual(
      shouldAutoPromptUpdate({
        version: "0.7.4",
        currentVersion: "0.7.2",
        nowMs: now,
        state: {},
        sessionDismissedVersion: "0.7.3",
      }),
      { prompt: true, reason: "ok" },
    );

    // 4. Snoozed for 24h -> stays quiet during 24h, resumes after 24h, or immediately for 0.7.4
    const snoozedState = applySnoozeAction(markCheckedAt({}, now), "0.7.3", now);
    assert.equal(snoozedState.snoozedUntil, now + UPDATE_SNOOZE_MS);
    assert.equal(
      shouldAutoPromptUpdate({
        version: "0.7.3",
        currentVersion: "0.7.2",
        nowMs: now + 60_000,
        state: snoozedState,
      }).reason,
      "snoozed",
    );
    assert.equal(
      shouldAutoPromptUpdate({
        version: "0.7.3",
        currentVersion: "0.7.2",
        nowMs: now + UPDATE_SNOOZE_MS,
        state: snoozedState,
      }).prompt,
      true,
    );
    assert.equal(
      shouldAutoPromptUpdate({
        version: "0.7.4",
        currentVersion: "0.7.2",
        nowMs: now + 60_000,
        state: snoozedState,
      }).prompt,
      true,
    );

    // 5. Skipped version -> suppresses 0.7.3 forever, re-prompts for 0.7.4
    const skippedState = applySkipVersionAction(snoozedState, "0.7.3");
    assert.equal(skippedState.snoozedVersion, undefined);
    assert.deepEqual(
      shouldAutoPromptUpdate({
        version: "0.7.3",
        currentVersion: "0.7.2",
        nowMs: now + 10 * UPDATE_SNOOZE_MS,
        state: skippedState,
      }),
      { prompt: false, reason: "skipped_version" },
    );
    assert.deepEqual(
      shouldAutoPromptUpdate({
        version: "0.7.4",
        currentVersion: "0.7.2",
        nowMs: now + 10 * UPDATE_SNOOZE_MS,
        state: skippedState,
      }),
      { prompt: true, reason: "ok" },
    );
  });

  it("clamps absurd clock-skew snooze timestamps and purges stale markers after upgrade", () => {
    const now = 1_700_000_000_000;
    const clamped = normalizeUpdatePromptState(
      {
        snoozedVersion: "0.7.3",
        snoozedUntil: now + 365 * 24 * 60 * 60 * 1000,
        skippedVersion: "0.7.2",
        lastCheckedAt: now + 999_999,
      },
      "0.7.2",
      now,
    );
    assert.equal(clamped.snoozedUntil, now + UPDATE_MAX_SNOOZE_MS);
    assert.equal(clamped.skippedVersion, undefined);
    assert.equal(clamped.lastCheckedAt, now);

    // Once user upgrades to 0.7.3, old snooze for 0.7.3 is purged
    const postUpgrade = normalizeUpdatePromptState(clamped, "0.7.3", now);
    assert.equal(postUpgrade.snoozedVersion, undefined);
    assert.equal(postUpgrade.snoozedUntil, undefined);
  });

  it("detects web server restart via target version, rotated csrfToken, or new instanceId", () => {
    assert.equal(isServerRestarted(null, "0.8.3", "tok_old", "inst_1"), false);
    assert.equal(
      isServerRestarted({ version: "0.8.2", csrfToken: "tok_old", instanceId: "inst_1" }, "0.8.3", "tok_old", "inst_1"),
      false,
    );
    assert.equal(
      isServerRestarted({ version: "0.8.3", csrfToken: "tok_old", instanceId: "inst_1" }, "0.8.3", "tok_old", "inst_1"),
      true,
    );
    assert.equal(
      isServerRestarted({ version: "0.8.2", csrfToken: "tok_new", instanceId: "inst_1" }, "0.8.3", "tok_old", "inst_1"),
      true,
    );
    assert.equal(
      isServerRestarted({ version: "0.8.2", csrfToken: "tok_old", instanceId: "inst_2" }, "0.8.3", "tok_old", "inst_1"),
      true,
    );
  });
});
