import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { resolveModalHydration } from "../src/utils/modalHydration.ts";

describe("resolveModalHydration", () => {
  it("hydrates once when opened with data present", () => {
    const res = resolveModalHydration({
      open: true,
      alreadyHydrated: false,
      hasData: true,
    });
    assert.deepEqual(res, { shouldHydrate: true, nextHydrated: true });
  });

  it("ignores repeated background prop refreshes while modal stays open", () => {
    let hydrated = false;

    const onOpen = resolveModalHydration({
      open: true,
      alreadyHydrated: hydrated,
      hasData: true,
    });
    assert.deepEqual(onOpen, { shouldHydrate: true, nextHydrated: true });
    hydrated = onOpen.nextHydrated;

    // Simulates 30s silentProbe, visibilitychange, hydrating poll, and onSaved refresh
    for (let i = 0; i < 4; i += 1) {
      const onRefresh = resolveModalHydration({
        open: true,
        alreadyHydrated: hydrated,
        hasData: true,
      });
      assert.deepEqual(onRefresh, { shouldHydrate: false, nextHydrated: true });
      hydrated = onRefresh.nextHydrated;
    }
  });

  it("waits when opened before data arrives, hydrates once on arrival, and ignores later refreshes", () => {
    let hydrated = false;

    const beforeData = resolveModalHydration({
      open: true,
      alreadyHydrated: hydrated,
      hasData: false,
    });
    assert.deepEqual(beforeData, { shouldHydrate: false, nextHydrated: false });
    hydrated = beforeData.nextHydrated;

    const onArrival = resolveModalHydration({
      open: true,
      alreadyHydrated: hydrated,
      hasData: true,
    });
    assert.deepEqual(onArrival, { shouldHydrate: true, nextHydrated: true });
    hydrated = onArrival.nextHydrated;

    const laterRefresh = resolveModalHydration({
      open: true,
      alreadyHydrated: hydrated,
      hasData: true,
    });
    assert.deepEqual(laterRefresh, { shouldHydrate: false, nextHydrated: true });
  });

  it("resets on close and re-hydrates cleanly on the next open", () => {
    const onClose = resolveModalHydration({
      open: false,
      alreadyHydrated: true,
      hasData: true,
    });
    assert.deepEqual(onClose, { shouldHydrate: false, nextHydrated: false });

    const onReopen = resolveModalHydration({
      open: true,
      alreadyHydrated: onClose.nextHydrated,
      hasData: true,
    });
    assert.deepEqual(onReopen, { shouldHydrate: true, nextHydrated: true });
  });

  it("handles AskHomePage fallback when assistantConfig is null after configLoading finishes", () => {
    const assistantConfig = null;
    const configLoading = false;
    const hasData = Boolean(assistantConfig) || !configLoading;

    const first = resolveModalHydration({
      open: true,
      alreadyHydrated: false,
      hasData,
    });
    assert.deepEqual(first, { shouldHydrate: true, nextHydrated: true });

    const subsequent = resolveModalHydration({
      open: true,
      alreadyHydrated: first.nextHydrated,
      hasData: true,
    });
    assert.deepEqual(subsequent, { shouldHydrate: false, nextHydrated: true });
  });
});
