import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  POLL_FAST_INTERVAL_MS,
  areProjectUrlsExpired,
  createProjectTracker,
  creditCheckoutArguments,
  isExpirationStale,
  isWaitingStatus,
  projectReadToolCall,
  shouldTrackProject,
  type TrackOutcome,
  type TrackTrigger,
} from "./polling.ts";

const T0 = Date.parse("2026-12-16T12:00:00.000Z");
const FRESH = "2026-12-16T14:00:00.000Z";
const EXPIRED = "2026-12-16T11:55:00.000Z";

/** Mounts a fake result card: injected clock/visibility, wired to the helpers the way App.tsx wires them. */
function mountCard(card: { status: string; expiresAt: string }, nextStatuses: string[] = []) {
  let now = T0;
  let hidden = false;
  let nextId = 0;
  const timers = new Map<number, { at: number; fn: () => void }>();
  const reads: string[] = [];
  const flush = async () => { for (let i = 0; i < 6; i += 1) await Promise.resolve(); };

  const tracker = createProjectTracker({
    initialTrigger: "mount",
    isHidden: () => hidden,
    now: () => now,
    schedule: (fn, delayMs) => { timers.set(++nextId, { at: now + delayMs, fn }); return nextId; },
    cancel: (id) => { timers.delete(id as number); },
    onTrack: async (trigger): Promise<TrackOutcome> => {
      const project = {
        exact_download_urls: ["https://videos.magichour.ai/v/1.mp4?sig=1"],
        download_expiration_metadata: [{ download_index: "0", expires_at: card.expiresAt }],
      };
      const urlsExpired = card.status === "complete" && areProjectUrlsExpired(project, now);
      if (!shouldTrackProject({ trigger, canReadProject: true, status: card.status, urlsExpired, hasFeedback: false })) {
        return "stop";
      }
      reads.push(projectReadToolCall("video", "vid-1").name);
      card.status = nextStatuses.shift() ?? card.status;
      card.expiresAt = FRESH; // each read returns freshly signed URLs
      return isWaitingStatus(card.status) ? "continue" : "stop";
    },
  });

  const advanceBy = async (ms: number) => {
    const target = now + ms;
    for (;;) {
      const [id, next] = [...timers].filter(([, t]) => t.at <= target).sort((a, b) => a[1].at - b[1].at)[0] ?? [];
      if (id === undefined || !next) break;
      timers.delete(id);
      now = next.at;
      next.fn();
      await flush();
    }
    now = target;
  };

  return {
    reads,
    pendingTimers: () => timers.size,
    advanceBy,
    async mount() { tracker.onVisibilityChange(); await flush(); },
    async switchTabs(times: number, awayMs = 5_000) {
      for (let i = 0; i < times; i += 1) {
        hidden = true;
        tracker.onVisibilityChange();
        await advanceBy(awayMs);
        hidden = false;
        tracker.onVisibilityChange();
        await flush();
      }
    },
    dispose: () => tracker.dispose(),
  };
}

describe("result card polling", () => {
  it("makes zero reads for a completed project with fresh URLs, on mount and across tab switches", async () => {
    const card = mountCard({ status: "complete", expiresAt: FRESH });
    await card.mount();
    await card.switchTabs(3);
    assert.deepEqual(card.reads, []);
    assert.equal(card.pendingTimers(), 0);
    card.dispose();
  });

  it("refreshes a completed project with expired URLs exactly once and does not loop", async () => {
    const card = mountCard({ status: "complete", expiresAt: EXPIRED });
    await card.mount();
    assert.equal(card.reads.length, 1);
    assert.equal(card.pendingTimers(), 0);
    await card.advanceBy(60_000);
    await card.switchTabs(3);
    assert.equal(card.reads.length, 1);
    card.dispose();
  });

  it("polls a rendering project with single-shot get_*_project reads and stops once complete", async () => {
    const card = mountCard({ status: "queued", expiresAt: FRESH }, ["rendering", "rendering", "complete"]);
    await card.mount();
    await card.advanceBy(POLL_FAST_INTERVAL_MS * 2);
    assert.deepEqual(card.reads, ["get_video_project", "get_video_project", "get_video_project"]);
    assert.equal(card.pendingTimers(), 0);
    await card.advanceBy(60_000);
    await card.switchTabs(2);
    assert.equal(card.reads.length, 3);
    card.dispose();
  });

  it("builds get_*_project calls, never wait_for_*_project", () => {
    for (const type of ["image", "video", "audio"] as const) {
      assert.deepEqual(projectReadToolCall(type, "p-1"), { name: `get_${type}_project`, arguments: { id: "p-1" } });
    }
  });

  it("ignores invalid expiry timestamps", () => {
    assert.equal(isExpirationStale("not-a-date", T0), false);
  });
});

describe("shouldTrackProject", () => {
  type Row = [TrackTrigger, string, { expired?: boolean; feedback?: boolean; unreadable?: boolean }, boolean];
  const rows: Row[] = [
    ["mount", "complete", {}, false],
    ["visible", "complete", {}, false],
    ["poll", "complete", {}, false],
    ["manual", "complete", {}, true],
    ["mount", "complete", { expired: true }, true],
    ["visible", "complete", { expired: true }, true],
    ["poll", "complete", { expired: true }, false],
    ["visible", "complete", { expired: true, feedback: true }, false],
    ["mount", "rendering", {}, true],
    ["poll", "queued", {}, true],
    ["poll", "rendering", { feedback: true }, false],
    ["pause", "rendering", {}, true],
    ["mount", "draft", {}, false],
    ["manual", "queued", { unreadable: true }, false],
  ];
  for (const [trigger, status, { expired = false, feedback = false, unreadable = false }, expected] of rows) {
    it(`${trigger} / ${status}${expired ? " / expired" : ""}${feedback ? " / feedback" : ""}${unreadable ? " / unreadable" : ""} -> ${expected}`, () => {
      assert.equal(
        shouldTrackProject({ trigger, status, canReadProject: !unreadable, urlsExpired: expired, hasFeedback: feedback }),
        expected,
      );
    });
  }
});

describe("creditCheckoutArguments", () => {
  it("rounds fractional shortfalls up and omits non-positive or invalid ones", () => {
    const cases: Array<[unknown, { credit_shortfall?: number }]> = [
      [0.01, { credit_shortfall: 1 }],
      [1.2, { credit_shortfall: 2 }],
      [50, { credit_shortfall: 50 }],
      [0, {}],
      [-5, {}],
      [Number.NaN, {}],
      [null, {}],
    ];
    for (const [input, expected] of cases) assert.deepEqual(creditCheckoutArguments(input), expected, String(input));
  });
});
