import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  activeTokenGroup,
  buildUserGroupOptions,
  canEditTokenVaults,
  cleanCustomGroupVaultMap,
  FIXED_ALL_GROUP,
  FLEXIBLE_READER_GROUP,
  selectTokenGroup,
  validateCustomGroupVaultMap,
  vaultsForGroupSelection,
} from "../src/utils/userGroups.ts";

describe("userGroups helpers", () => {
  it("builds built-in all/reader options followed by custom groups without admin", () => {
    const opts = buildUserGroupOptions({
      finance: ["wiki-fin", "wiki-fin"],
      admin: ["*"],
      all: ["wiki-a"],
      reader: ["wiki-a"],
      "*": ["wiki-a"],
      empty: [],
      ops: ["wiki-a", "*"],
    });
    assert.deepEqual(
      opts.map((o) => [o.id, o.kind, o.fixedVaults]),
      [
        [FIXED_ALL_GROUP, "all", ["*"]],
        [FLEXIBLE_READER_GROUP, "reader", null],
        ["finance", "custom", ["wiki-fin"]],
        ["empty", "custom", []],
        ["ops", "custom", ["*"]],
      ],
    );
  });

  it("falls back legacy admin tokens to reader instead of first custom group", () => {
    const groupVaults = { finance: ["wiki-fin"], rd: ["wiki-rd"] };
    assert.equal(activeTokenGroup(["admin"], groupVaults), "reader");
    assert.equal(activeTokenGroup([], groupVaults), "reader");
    assert.equal(activeTokenGroup(["*"], groupVaults), "reader");
    assert.equal(activeTokenGroup(["reader", "rd"], groupVaults), "rd");
    assert.equal(activeTokenGroup(["all", "rd"], groupVaults), "all");
    assert.equal(activeTokenGroup(["legacy-role"], groupVaults), "legacy-role");
  });

  it("only allows editing vaults on reader and locks all/custom groups without failing open", () => {
    const groupVaults = { finance: ["wiki-fin"], broken: [] };
    assert.equal(canEditTokenVaults("reader"), true);
    assert.equal(canEditTokenVaults("all"), false);
    assert.equal(canEditTokenVaults("finance"), false);

    assert.deepEqual(vaultsForGroupSelection("all", groupVaults, ["wiki-a"]), ["*"]);
    assert.deepEqual(vaultsForGroupSelection("reader", groupVaults, ["wiki-a"]), ["wiki-a"]);
    assert.deepEqual(vaultsForGroupSelection("finance", groupVaults, ["wiki-a"]), ["wiki-fin"]);
    assert.deepEqual(vaultsForGroupSelection("broken", groupVaults, ["wiki-a"]), []);

    assert.deepEqual(selectTokenGroup("finance", groupVaults, ["*"]), {
      groups: ["finance"],
      vaults: ["wiki-fin"],
    });
  });

  it("validates raw custom group maps including empty vault lists and reserved names", () => {
    assert.match(validateCustomGroupVaultMap({ "   ": ["wiki-a"] }) || "", /不能为空/);
    assert.match(validateCustomGroupVaultMap({ admin: ["*"] }) || "", /内置用户组/);
    assert.match(validateCustomGroupVaultMap({ all: ["*"] }) || "", /内置用户组/);
    assert.match(validateCustomGroupVaultMap({ reader: ["wiki-a"] }) || "", /内置用户组/);
    assert.match(validateCustomGroupVaultMap({ "*": ["wiki-a"] }) || "", /内置用户组/);
    assert.match(validateCustomGroupVaultMap({ dept: [] }) || "", /至少需要选择一个知识库/);
    assert.match(validateCustomGroupVaultMap({ dept: ["  "] }) || "", /至少需要选择一个知识库/);
    assert.equal(validateCustomGroupVaultMap({ dept: ["wiki-a", "wiki-b"] }), null);
    assert.equal(validateCustomGroupVaultMap({ dept: ["wiki-a", "*"] }), null);

    assert.deepEqual(
      cleanCustomGroupVaultMap({
        " dept ": ["wiki-a", "wiki-a", "wiki-b"],
        wide: ["wiki-a", "*"],
        admin: ["*"],
        empty: [],
      }),
      { dept: ["wiki-a", "wiki-b"], wide: ["*"] },
    );
  });
});
