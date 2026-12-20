import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  computeRemainingSeconds,
  formatVerifyCode,
  pruneDismissedPairIds,
  shouldAutoOpenPairModal,
  syncPairExpiries,
  syncPairSelections,
  validatePairSelection,
} from "../src/utils/devicePairing.ts";
import type { DevicePairRequest, DevicePairVaultOption } from "../src/types.ts";

function makeReq(overrides: Partial<DevicePairRequest> = {}): DevicePairRequest {
  return {
    request_id: "pr_1",
    device_id: "eva_watch_1",
    device_name: "EVA S31",
    client_ip: "192.168.1.50",
    verify_code: "123456",
    requested_scopes: ["kb:context", "kb:ask", "memory:read", "memory:write"],
    created_at: 1_700_000_000,
    expires_in: 120,
    ...overrides,
  };
}

const sampleVaults: DevicePairVaultOption[] = [
  { id: "wiki", name: "弓网科技", sensitive: false },
  { id: "wiki-personal", name: "个人信息", sensitive: true },
];

describe("devicePairing helpers", () => {
  it("formats 6-digit verification codes with a middle space and falls back cleanly", () => {
    assert.equal(formatVerifyCode("123456"), "123 456");
    assert.equal(formatVerifyCode(" 987 654 "), "987 654");
    assert.equal(formatVerifyCode("ABCD"), "ABCD");
    assert.equal(formatVerifyCode("12345"), "12345");
    assert.equal(formatVerifyCode(""), "");
  });

  it("initializes selections, preserves user edits across polls, filters removed vaults, and drops expired requests", () => {
    const req1 = makeReq({ request_id: "pr_1" });
    const req2 = makeReq({ request_id: "pr_2", requested_scopes: ["memory:read"] });

    // Initial poll initializes defaults
    const s1 = syncPairSelections({}, [req1], sampleVaults);
    assert.deepEqual(s1.pr_1, {
      vaults: ["wiki", "wiki-personal"],
      scopes: ["kb:context", "kb:ask", "memory:read", "memory:write"],
    });

    // User unchecks wiki-personal and kb:ask, then a poll arrives with req2 and wiki-personal removed
    const edited = {
      pr_1: {
        vaults: ["wiki", "wiki-personal"],
        scopes: ["kb:context", "memory:read"] as ("kb:context" | "memory:read")[],
      },
    };
    const s2 = syncPairSelections(edited, [req1, req2], [sampleVaults[0]]);
    assert.deepEqual(s2.pr_1, {
      vaults: ["wiki"],
      scopes: ["kb:context", "memory:read"],
    });
    assert.deepEqual(s2.pr_2, {
      vaults: ["wiki"],
      scopes: ["memory:read"],
    });

    // Next poll drops expired pr_1
    const s3 = syncPairSelections(s2, [req2], [sampleVaults[0]]);
    assert.equal("pr_1" in s3, false);
    assert.equal("pr_2" in s3, true);
  });

  it("strips KB scopes on initial setup when no local vaults are ready so memory-only pairing works", () => {
    const req = makeReq({ request_id: "pr_mem" });
    const sel = syncPairSelections({}, [req], []);
    assert.deepEqual(sel.pr_mem, {
      vaults: [],
      scopes: ["memory:read", "memory:write"],
    });
    assert.deepEqual(validatePairSelection(sel.pr_mem), { valid: true, error: "" });
  });

  it("prunes dismissed IDs and gates auto-opening cleanly", () => {
    const req1 = makeReq({ request_id: "pr_1" });
    const req2 = makeReq({ request_id: "pr_2" });

    assert.equal(
      shouldAutoOpenPairModal({
        requests: [req1],
        dismissedIds: new Set(),
        modalOpen: false,
        hasOtherOpenModal: false,
      }),
      true,
    );
    assert.equal(
      shouldAutoOpenPairModal({
        requests: [req1],
        dismissedIds: new Set(),
        modalOpen: false,
        hasOtherOpenModal: true,
      }),
      false,
    );
    assert.equal(
      shouldAutoOpenPairModal({
        requests: [req1],
        dismissedIds: new Set(["pr_1"]),
        modalOpen: false,
        hasOtherOpenModal: false,
      }),
      false,
    );
    assert.equal(
      shouldAutoOpenPairModal({
        requests: [req1, req2],
        dismissedIds: new Set(["pr_1"]),
        modalOpen: false,
        hasOtherOpenModal: false,
      }),
      true,
    );
    assert.equal(
      shouldAutoOpenPairModal({
        requests: [req1],
        dismissedIds: new Set(),
        modalOpen: true,
        hasOtherOpenModal: false,
      }),
      false,
    );

    const pruned = pruneDismissedPairIds(new Set(["pr_1", "pr_old"]), [req1, req2]);
    assert.deepEqual([...pruned], ["pr_1"]);
  });

  it("validates scope and vault combinations accurately", () => {
    assert.equal(validatePairSelection({ vaults: ["wiki"], scopes: [] }).valid, false);
    assert.equal(
      validatePairSelection({ vaults: [], scopes: ["kb:context"] }).valid,
      false,
    );
    assert.equal(
      validatePairSelection({ vaults: [], scopes: ["kb:ask", "memory:read"] }).valid,
      false,
    );
    assert.equal(
      validatePairSelection({ vaults: [], scopes: ["memory:read", "memory:write"] }).valid,
      true,
    );
    assert.equal(
      validatePairSelection({ vaults: ["wiki"], scopes: ["kb:ask"] }).valid,
      true,
    );
  });

  it("computes remaining countdown seconds and clamps at zero", () => {
    const now = 1_700_000_000_000;
    const req = makeReq({ request_id: "pr_1", expires_in: 45 });
    const expiries = syncPairExpiries([req], now);
    assert.equal(computeRemainingSeconds(expiries.pr_1, 45, now), 45);
    assert.equal(computeRemainingSeconds(expiries.pr_1, 45, now + 10_200), 35);
    assert.equal(computeRemainingSeconds(expiries.pr_1, 45, now + 60_000), 0);
    assert.equal(computeRemainingSeconds(undefined, 12.8, now), 12);
    assert.equal(computeRemainingSeconds(undefined, -3, now), 0);
  });
});
