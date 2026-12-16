import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { parseImaClipboardCredentials } from "../src/utils/imaCredentials.ts";

describe("parseImaClipboardCredentials", () => {
  it("parses exact Tencent ima one-click copy multi-line output", () => {
    const raw = "API Key: sk_live_abc123456789\nClient ID: cid_9876543210";
    assert.deepEqual(parseImaClipboardCredentials(raw), {
      apiKey: "sk_live_abc123456789",
      clientId: "cid_9876543210",
    });
  });

  it("parses reversed order and Chinese full-width colons", () => {
    const raw = "Client ID：cid_alpha_123\r\nAPI Key：key_beta_456";
    assert.deepEqual(parseImaClipboardCredentials(raw), {
      clientId: "cid_alpha_123",
      apiKey: "key_beta_456",
    });
  });

  it("parses header-style labels and special token characters", () => {
    const raw =
      'ima-openapi-clientid: "cid.123-456_789"\nima-openapi-apikey: key+abc/def=ghi.jkl';
    assert.deepEqual(parseImaClipboardCredentials(raw), {
      clientId: "cid.123-456_789",
      apiKey: "key+abc/def=ghi.jkl",
    });
  });

  it("returns null for bare unlabeled single string pastes", () => {
    assert.equal(parseImaClipboardCredentials("sk_live_only_a_single_token"), null);
    assert.equal(parseImaClipboardCredentials("   "), null);
  });
});
