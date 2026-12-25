import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { isStaleCsrfError } from "../src/utils/csrf.ts";

describe("isStaleCsrfError", () => {
  it("matches 403 responses reporting missing or invalid session CSRF/admin token", () => {
    assert.equal(
      isStaleCsrfError(
        403,
        JSON.stringify({ error: "Missing or invalid X-WCTX-CSRF / X-WCTX-Admin-Token session token" }),
      ),
      true,
    );
    assert.equal(isStaleCsrfError(403, "Invalid X-WCTX-CSRF"), true);
    assert.equal(isStaleCsrfError(403, "expired session token"), true);
  });

  it("rejects non-CSRF 403 responses and non-403 status codes", () => {
    assert.equal(
      isStaleCsrfError(403, JSON.stringify({ error: "当前控制台绑定方式下禁止问答" })),
      false,
    );
    assert.equal(isStaleCsrfError(403, JSON.stringify({ error: "Forbidden vault" })), false);
    assert.equal(isStaleCsrfError(401, "Missing or invalid X-WCTX-CSRF"), false);
    assert.equal(isStaleCsrfError(500, "session token error"), false);
  });
});
