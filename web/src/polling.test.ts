import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  POLL_FAST_INTERVAL_MS,
  POLL_PAUSE_AFTER_MS,
  POLL_SLOW_INTERVAL_MS,
  areProjectUrlsExpired,
  createProjectTracker,
  creditCheckoutArguments,
  isDownloadExpiredAt,
  isExpirationStale,
  isWaitingStatus,
  pollDelayMs,
  projectReadToolCall,
  shouldTrackProject,
  validCreditShortfall,
  type TrackOutcome,
  type TrackTrigger,
} from "./polling.ts";

describe("URL expiration helpers", () => {
  const now = Date.parse("2026-12-16T12:00:00.000Z");

  it("treats future timestamps outside the 30s buffer as fresh", () => {
    assert.equal(isExpirationStale("2026-12-16T12:05:00.000Z", now), false);
    assert.equal(isExpirationStale("2026-12-16T12:00:30.001Z", now), false);
  });

  it("treats past and near-expiry timestamps within 30s as stale", () => {
    assert.equal(isExpirationStale("2026-12-16T12:00:30.000Z", now), true);
    assert.equal(isExpirationStale("2026-12-16T12:00:15.000Z", now), true);
    assert.equal(isExpirationStale("2026-12-16T11:59:00.000Z", now), true);
  });

  it("ignores missing or invalid timestamps", () => {
    assert.equal(isExpirationStale(undefined, now), false);
    assert.equal(isExpirationStale("", now), false);
    assert.equal(isExpirationStale("not-a-date", now), false);
  });

  it("checks expiration metadata per download and across the project", () => {
    const project = {
      exact_download_urls: [
        "https://videos.magichour.ai/p/1.png?sig=1",
        "https://videos.magichour.ai/p/2.png?sig=2",
      ],
      download_expiration_metadata: [
        { download_index: "0", expires_at: "2026-12-16T13:00:00.000Z" },
        { download_index: "1", expires_at: "2026-12-16T12:00:10.000Z" },
      ],
    };

    assert.equal(isDownloadExpiredAt(project, 0, now), false);
    assert.equal(isDownloadExpiredAt(project, 1, now), true);
    assert.equal(isDownloadExpiredAt(project, -1, now), false);
    assert.equal(areProjectUrlsExpired(project, now), true);
  });

  it("returns false when there are no download URLs or no expiration metadata", () => {
    assert.equal(
      areProjectUrlsExpired({
        exact_download_urls: [],
        download_expiration_metadata: [{ download_index: "0", expires_at: "2026-12-16T11:00:00.000Z" }],
      }, now),
      false,
    );
    assert.equal(
      areProjectUrlsExpired({
        exact_download_urls: ["https://videos.magichour.ai/p/1.png?sig=1"],
      }, now),
      false,
    );
  });

  it("falls back to downloads[].expires_at when metadata array is absent", () => {
    const project = {
      exact_download_urls: ["https://videos.magichour.ai/p/1.mp4?sig=1"],
      downloads: [{ url: "https://videos.magichour.ai/p/1.mp4?sig=1", expires_at: "2026-12-16T11:59:00.000Z" }],
    };

    assert.equal(isDownloadExpiredAt(project, 0, now), true);
    assert.equal(areProjectUrlsExpired(project, now), true);
  });
});

describe("shouldTrackProject", () => {
  it("never auto-polls completed projects with fresh URLs on mount or visibilitychange", () => {
    for (const trigger of ["mount", "visible", "poll", "pause"] as const) {
      assert.equal(
        shouldTrackProject({ trigger, canReadProject: true, status: "complete", urlsExpired: false, hasFeedback: false }),
        false,
        `expected ${trigger} to not poll a fresh completed project`,
      );
    }
    assert.equal(
      shouldTrackProject({ trigger: "manual", canReadProject: true, status: "complete", urlsExpired: false, hasFeedback: false }),
      true,
    );
  });

  it("refreshes completed projects once on mount or visibilitychange only when URLs are expired and no feedback is shown", () => {
    assert.equal(
      shouldTrackProject({ trigger: "mount", canReadProject: true, status: "complete", urlsExpired: true, hasFeedback: false }),
      true,
    );
    assert.equal(
      shouldTrackProject({ trigger: "visible", canReadProject: true, status: "complete", urlsExpired: true, hasFeedback: false }),
      true,
    );
    assert.equal(
      shouldTrackProject({ trigger: "poll", canReadProject: true, status: "complete", urlsExpired: true, hasFeedback: false }),
      false,
    );
    assert.equal(
      shouldTrackProject({ trigger: "visible", canReadProject: true, status: "complete", urlsExpired: true, hasFeedback: true }),
      false,
    );
    assert.equal(
      shouldTrackProject({ trigger: "manual", canReadProject: true, status: "complete", urlsExpired: true, hasFeedback: true }),
      true,
    );
  });

  it("polls waiting projects on mount, visibilitychange, manual resume, and scheduled ticks", () => {
    for (const status of ["waiting", "queued", "rendering", "processing", "pending", "timeout"]) {
      assert.equal(
        shouldTrackProject({ trigger: "mount", canReadProject: true, status, urlsExpired: false, hasFeedback: false }),
        true,
      );
      assert.equal(
        shouldTrackProject({ trigger: "poll", canReadProject: true, status, urlsExpired: false, hasFeedback: false }),
        true,
      );
      assert.equal(
        shouldTrackProject({ trigger: "poll", canReadProject: true, status, urlsExpired: false, hasFeedback: true }),
        false,
      );
      assert.equal(
        shouldTrackProject({ trigger: "visible", canReadProject: true, status, urlsExpired: false, hasFeedback: true }),
        true,
      );
      assert.equal(
        shouldTrackProject({ trigger: "manual", canReadProject: true, status, urlsExpired: false, hasFeedback: true }),
        true,
      );
    }
  });

  it("does not auto-poll unknown non-waiting statuses until manually checked", () => {
    assert.equal(
      shouldTrackProject({ trigger: "mount", canReadProject: true, status: "draft", urlsExpired: false, hasFeedback: false }),
      false,
    );
    assert.equal(
      shouldTrackProject({ trigger: "visible", canReadProject: true, status: "draft", urlsExpired: false, hasFeedback: false }),
      false,
    );
    assert.equal(
      shouldTrackProject({ trigger: "manual", canReadProject: true, status: "draft", urlsExpired: false, hasFeedback: false }),
      true,
    );
  });

  it("never polls when canReadProject is false", () => {
    for (const trigger of ["mount", "visible", "manual", "poll", "pause"] as const) {
      assert.equal(
        shouldTrackProject({ trigger, canReadProject: false, status: "queued", urlsExpired: true, hasFeedback: false }),
        false,
      );
    }
  });
});

describe("createProjectTracker", () => {
  type ScheduledTask = { id: number; runAt: number; fn: () => void };

  function makeHarness() {
    let nowMs = Date.parse("2026-12-16T12:00:00.000Z");
    let hidden = false;
    let nextId = 1;
    const tasks = new Map<number, ScheduledTask>();

    const flushMicrotasks = async () => {
      for (let i = 0; i < 6; i += 1) await Promise.resolve();
    };

    return {
      now: () => nowMs,
      setHidden(value: boolean) { hidden = value; },
      isHidden: () => hidden,
      pendingTimers: () => tasks.size,
      schedule(fn: () => void, delayMs: number) {
        const id = nextId++;
        tasks.set(id, { id, runAt: nowMs + delayMs, fn });
        return id;
      },
      cancel(handle: unknown) {
        tasks.delete(handle as number);
      },
      async advanceBy(ms: number) {
        const target = nowMs + ms;
        while (true) {
          const next = [...tasks.values()]
            .filter((task) => task.runAt <= target)
            .sort((a, b) => a.runAt - b.runAt)[0];
          if (!next) break;
          tasks.delete(next.id);
          nowMs = next.runAt;
          next.fn();
          await flushMicrotasks();
        }
        nowMs = target;
      },
      flushMicrotasks,
    };
  }

  it("makes 0 polling calls on mount and across repeated tab switches for a completed project with fresh URLs", async () => {
    const harness = makeHarness();
    const project = {
      id: "vid-1",
      project_type: "video",
      status: "complete",
      exact_download_urls: ["https://videos.magichour.ai/v/1.mp4?sig=fresh"],
      download_expiration_metadata: [{ download_index: "0", expires_at: "2026-12-16T14:00:00.000Z" }],
    };
    const calls: string[] = [];

    const tracker = createProjectTracker({
      initialTrigger: "mount",
      isHidden: harness.isHidden,
      now: harness.now,
      schedule: harness.schedule,
      cancel: harness.cancel,
      onTrack: async (trigger): Promise<TrackOutcome> => {
        const urlsExpired = project.status === "complete" && areProjectUrlsExpired(project, harness.now());
        if (!shouldTrackProject({ trigger, canReadProject: true, status: project.status, urlsExpired, hasFeedback: false })) {
          return "stop";
        }
        calls.push(trigger);
        return "stop";
      },
    });

    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.deepEqual(calls, []);
    assert.equal(harness.pendingTimers(), 0);

    // Simulate switching away and returning to the tab three times while URLs remain fresh.
    for (let i = 0; i < 3; i += 1) {
      harness.setHidden(true);
      tracker.onVisibilityChange();
      await harness.advanceBy(5_000);
      harness.setHidden(false);
      tracker.onVisibilityChange();
      await harness.flushMicrotasks();
    }

    assert.deepEqual(calls, []);
    assert.equal(harness.pendingTimers(), 0);
    tracker.dispose();
  });

  it("refreshes a completed project once when URLs expire and never loops even under clock skew", async () => {
    const harness = makeHarness();
    let project = {
      id: "img-1",
      project_type: "image",
      status: "complete",
      exact_download_urls: ["https://videos.magichour.ai/i/1.png?sig=old"],
      download_expiration_metadata: [{ download_index: "0", expires_at: "2026-12-16T11:55:00.000Z" }],
    };
    const calls: TrackTrigger[] = [];

    const tracker = createProjectTracker({
      initialTrigger: "mount",
      isHidden: harness.isHidden,
      now: harness.now,
      schedule: harness.schedule,
      cancel: harness.cancel,
      onTrack: async (trigger): Promise<TrackOutcome> => {
        const urlsExpired = project.status === "complete" && areProjectUrlsExpired(project, harness.now());
        if (!shouldTrackProject({ trigger, canReadProject: true, status: project.status, urlsExpired, hasFeedback: false })) {
          return "stop";
        }
        calls.push(trigger);
        // Even if returned URL still looks expired (clock skew), completed status stops polling.
        return isWaitingStatus(project.status) ? "continue" : "stop";
      },
    });

    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.deepEqual(calls, ["mount"]);
    assert.equal(harness.pendingTimers(), 0);

    await harness.advanceBy(60_000);
    assert.deepEqual(calls, ["mount"]);

    // Now suppose URLs were refreshed to expire at 13:00 and user switches tabs before and after 13:00.
    project = {
      ...project,
      exact_download_urls: ["https://videos.magichour.ai/i/1.png?sig=fresh"],
      download_expiration_metadata: [{ download_index: "0", expires_at: "2026-12-16T13:00:00.000Z" }],
    };
    harness.setHidden(true);
    tracker.onVisibilityChange();
    harness.setHidden(false);
    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.deepEqual(calls, ["mount"]);

    // Advance past 13:00 and return to the tab -> triggers one refresh on visibilitychange.
    harness.setHidden(true);
    tracker.onVisibilityChange();
    await harness.advanceBy(70 * 60_000);
    harness.setHidden(false);
    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.deepEqual(calls, ["mount", "visible"]);
    assert.equal(harness.pendingTimers(), 0);
    tracker.dispose();
  });

  it("polls waiting projects at 2s then 10s, stops immediately upon completion, and stays idle on later tab switches", async () => {
    const harness = makeHarness();
    let status = "queued";
    let expiresAt = "2026-12-16T14:00:00.000Z";
    const responses = ["rendering", "rendering", "complete"];
    const calls: Array<{ trigger: TrackTrigger; elapsedMs: number; tool: string }> = [];
    const start = harness.now();

    const tracker = createProjectTracker({
      initialTrigger: "mount",
      isHidden: harness.isHidden,
      now: harness.now,
      schedule: harness.schedule,
      cancel: harness.cancel,
      onTrack: async (trigger): Promise<TrackOutcome> => {
        const project = {
          exact_download_urls: status === "complete" ? ["https://videos.magichour.ai/v/1.mp4?sig=1"] : [],
          download_expiration_metadata: status === "complete" ? [{ download_index: "0", expires_at: expiresAt }] : [],
        };
        const urlsExpired = status === "complete" && areProjectUrlsExpired(project, harness.now());
        if (!shouldTrackProject({ trigger, canReadProject: true, status, urlsExpired, hasFeedback: false })) {
          return "stop";
        }
        const tool = projectReadToolCall("video", "vid-1").name;
        calls.push({ trigger, elapsedMs: harness.now() - start, tool });
        status = responses.shift() ?? status;
        return isWaitingStatus(status) ? "continue" : "stop";
      },
    });

    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0], { trigger: "mount", elapsedMs: 0, tool: "get_video_project" });

    await harness.advanceBy(POLL_FAST_INTERVAL_MS);
    assert.equal(calls.length, 2);
    assert.deepEqual(calls[1], { trigger: "poll", elapsedMs: 2_000, tool: "get_video_project" });

    await harness.advanceBy(POLL_FAST_INTERVAL_MS);
    assert.equal(calls.length, 3);
    assert.deepEqual(calls[2], { trigger: "poll", elapsedMs: 4_000, tool: "get_video_project" });
    assert.equal(status, "complete");
    assert.equal(harness.pendingTimers(), 0);

    // Tab switch after completion must not poll again while URLs are fresh.
    harness.setHidden(true);
    tracker.onVisibilityChange();
    await harness.advanceBy(10_000);
    harness.setHidden(false);
    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.equal(calls.length, 3);
    tracker.dispose();
  });

  it("pauses after 180s and resumes when manually triggered", async () => {
    const harness = makeHarness();
    const triggers: TrackTrigger[] = [];
    let paused = false;

    const tracker = createProjectTracker({
      initialTrigger: "mount",
      isHidden: harness.isHidden,
      now: harness.now,
      schedule: harness.schedule,
      cancel: harness.cancel,
      onTrack: async (trigger): Promise<TrackOutcome> => {
        if (!shouldTrackProject({ trigger, canReadProject: true, status: "rendering", urlsExpired: false, hasFeedback: paused })) {
          return "stop";
        }
        triggers.push(trigger);
        if (trigger === "pause") {
          paused = true;
          return "stop";
        }
        return "continue";
      },
    });

    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    await harness.advanceBy(POLL_PAUSE_AFTER_MS + POLL_SLOW_INTERVAL_MS);

    assert.equal(paused, true);
    assert.equal(triggers[0], "mount");
    assert.equal(triggers.at(-1), "pause");
    assert.equal(harness.pendingTimers(), 0);
    tracker.dispose();

    // User clicks "Continue checking" -> new tracker starts with initialTrigger: "manual".
    const manualTriggers: TrackTrigger[] = [];
    const resumed = createProjectTracker({
      initialTrigger: "manual",
      isHidden: harness.isHidden,
      now: harness.now,
      schedule: harness.schedule,
      cancel: harness.cancel,
      onTrack: async (trigger): Promise<TrackOutcome> => {
        if (!shouldTrackProject({ trigger, canReadProject: true, status: "rendering", urlsExpired: false, hasFeedback: paused })) {
          return "stop";
        }
        manualTriggers.push(trigger);
        paused = false;
        return "stop";
      },
    });

    resumed.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.deepEqual(manualTriggers, ["manual"]);
    assert.equal(paused, false);
    resumed.dispose();
  });

  it("retries with the same trigger if a read is busy, and preserves initial trigger when mounted hidden", async () => {
    const harness = makeHarness();
    harness.setHidden(true);
    let busy = true;
    const seen: TrackTrigger[] = [];

    const tracker = createProjectTracker({
      initialTrigger: "manual",
      isHidden: harness.isHidden,
      now: harness.now,
      schedule: harness.schedule,
      cancel: harness.cancel,
      onTrack: async (trigger): Promise<TrackOutcome> => {
        seen.push(trigger);
        if (busy) {
          busy = false;
          return "busy";
        }
        return "stop";
      },
    });

    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.deepEqual(seen, []);

    harness.setHidden(false);
    tracker.onVisibilityChange();
    await harness.flushMicrotasks();
    assert.deepEqual(seen, ["manual"]);

    await harness.advanceBy(POLL_FAST_INTERVAL_MS);
    assert.deepEqual(seen, ["manual", "manual"]);
    assert.equal(harness.pendingTimers(), 0);
    tracker.dispose();
  });
});

describe("tool call, backoff, and credit checkout helpers", () => {
  it("uses single-shot get_*_project tools instead of wait_for_*_project", () => {
    assert.deepEqual(projectReadToolCall("video", "vid-1"), {
      name: "get_video_project",
      arguments: { id: "vid-1" },
    });
    assert.deepEqual(projectReadToolCall("image", "img-1"), {
      name: "get_image_project",
      arguments: { id: "img-1" },
    });
    assert.deepEqual(projectReadToolCall("audio", "aud-1"), {
      name: "get_audio_project",
      arguments: { id: "aud-1" },
    });
  });

  it("uses 2s polling for the first 30s and 10s thereafter", () => {
    assert.equal(pollDelayMs(0), POLL_FAST_INTERVAL_MS);
    assert.equal(pollDelayMs(29_999), POLL_FAST_INTERVAL_MS);
    assert.equal(pollDelayMs(30_000), POLL_SLOW_INTERVAL_MS);
  });

  it("normalizes credit shortfalls and rounds positive fractions up to satisfy ge=1", () => {
    assert.equal(validCreditShortfall(0.5), 0.5);
    assert.equal(validCreditShortfall(10), 10);
    assert.equal(validCreditShortfall(0), null);
    assert.equal(validCreditShortfall(-3), null);
    assert.equal(validCreditShortfall(Number.NaN), null);
    assert.equal(validCreditShortfall(Number.POSITIVE_INFINITY), null);
    assert.equal(validCreditShortfall("5"), null);

    assert.deepEqual(creditCheckoutArguments(0.01), { credit_shortfall: 1 });
    assert.deepEqual(creditCheckoutArguments(0.5), { credit_shortfall: 1 });
    assert.deepEqual(creditCheckoutArguments(1), { credit_shortfall: 1 });
    assert.deepEqual(creditCheckoutArguments(1.2), { credit_shortfall: 2 });
    assert.deepEqual(creditCheckoutArguments(50), { credit_shortfall: 50 });
    assert.deepEqual(creditCheckoutArguments(0), {});
    assert.deepEqual(creditCheckoutArguments(-5), {});
    assert.deepEqual(creditCheckoutArguments(null), {});
    assert.deepEqual(creditCheckoutArguments(undefined), {});
  });
});
