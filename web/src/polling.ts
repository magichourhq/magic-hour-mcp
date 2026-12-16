/** Pure polling, URL expiry, and credit checkout helpers for the project result card. */

export const URL_EXPIRY_BUFFER_MS = 30_000;
export const POLL_FAST_WINDOW_MS = 30_000;
export const POLL_FAST_INTERVAL_MS = 2_000;
export const POLL_SLOW_INTERVAL_MS = 10_000;
export const POLL_PAUSE_AFTER_MS = 180_000;

export const FAILED_STATUSES = new Set(["error", "canceled", "cancelled"]);
export const WAITING_STATUSES = new Set(["waiting", "queued", "rendering", "processing", "pending", "timeout"]);
export const READABLE_PROJECT_TYPES = new Set(["image", "video", "audio"]);

export type ReadableProjectType = "image" | "video" | "audio";
export type TrackTrigger = "mount" | "visible" | "manual" | "poll" | "pause";
export type TrackOutcome = "stop" | "busy" | "continue";

export type ProjectTrackerOptions = {
  initialTrigger: "mount" | "manual";
  isHidden: () => boolean;
  now?: () => number;
  schedule: (fn: () => void, delayMs: number) => unknown;
  cancel: (handle: unknown) => void;
  onTrack: (trigger: TrackTrigger) => Promise<TrackOutcome>;
};

export type TrackCheckInput = {
  trigger: TrackTrigger;
  canReadProject: boolean;
  status: string;
  urlsExpired: boolean;
  hasFeedback: boolean;
};

function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null ? value as Record<string, unknown> : {};
}

export function isFailedStatus(status: string): boolean {
  return FAILED_STATUSES.has(status);
}

export function isWaitingStatus(status: string): boolean {
  return WAITING_STATUSES.has(status);
}

export function isReadableProjectType(value: unknown): value is ReadableProjectType {
  return typeof value === "string" && READABLE_PROJECT_TYPES.has(value);
}

export function isExpirationStale(
  expiresAt: unknown,
  nowMs = Date.now(),
  bufferMs = URL_EXPIRY_BUFFER_MS,
): boolean {
  if (typeof expiresAt !== "string" || !expiresAt.trim()) return false;
  const parsed = Date.parse(expiresAt);
  return Number.isFinite(parsed) && parsed <= nowMs + bufferMs;
}

export function isDownloadExpiredAt(
  project: Record<string, unknown>,
  downloadIndex: number,
  nowMs = Date.now(),
  bufferMs = URL_EXPIRY_BUFFER_MS,
): boolean {
  if (downloadIndex < 0) return false;
  const metadata = Array.isArray(project.download_expiration_metadata) ? project.download_expiration_metadata : [];
  const entry = metadata.map(asRecord).find((item) => String(item.download_index) === String(downloadIndex));
  if (entry && "expires_at" in entry) {
    return isExpirationStale(entry.expires_at, nowMs, bufferMs);
  }
  const downloads = Array.isArray(project.downloads) ? project.downloads : [];
  if (downloadIndex < downloads.length) {
    return isExpirationStale(asRecord(downloads[downloadIndex]).expires_at, nowMs, bufferMs);
  }
  return false;
}

export function areProjectUrlsExpired(
  project: Record<string, unknown>,
  nowMs = Date.now(),
  bufferMs = URL_EXPIRY_BUFFER_MS,
): boolean {
  const rawUrls = Array.isArray(project.exact_download_urls) ? project.exact_download_urls : [];
  if (!rawUrls.length) return false;
  const metadata = Array.isArray(project.download_expiration_metadata) ? project.download_expiration_metadata : [];
  if (metadata.length) {
    return metadata.some((item) => isExpirationStale(asRecord(item).expires_at, nowMs, bufferMs));
  }
  const downloads = Array.isArray(project.downloads) ? project.downloads : [];
  if (downloads.length) {
    return downloads.some((item) => isExpirationStale(asRecord(item).expires_at, nowMs, bufferMs));
  }
  return false;
}

/**
 * Decides whether the result card should issue a status/refresh read for the given trigger.
 * - Completed projects with fresh URLs never auto-poll on mount or tab focus.
 * - Completed projects with expired/near-expiry URLs refresh once on mount or tab focus
 *   (unless a refresh error is already shown), and never enter a polling loop.
 * - Waiting projects poll on mount, tab focus, manual resume, and scheduled ticks.
 * - Manual clicks ("Check status" / "Continue checking" / "Try again") always perform a check.
 */
export function shouldTrackProject({
  trigger,
  canReadProject,
  status,
  urlsExpired,
  hasFeedback,
}: TrackCheckInput): boolean {
  if (!canReadProject) return false;
  const waiting = isWaitingStatus(status);
  if (trigger === "pause") return waiting && !hasFeedback;
  if (trigger === "manual") return true;
  if (trigger === "poll") return waiting && !hasFeedback;
  if (waiting) return true;
  return status === "complete" && urlsExpired && !hasFeedback;
}

export function pollDelayMs(elapsedMs: number): number {
  return elapsedMs < POLL_FAST_WINDOW_MS ? POLL_FAST_INTERVAL_MS : POLL_SLOW_INTERVAL_MS;
}

export function createProjectTracker({
  initialTrigger,
  isHidden,
  now = Date.now,
  schedule,
  cancel,
  onTrack,
}: ProjectTrackerOptions): { onVisibilityChange: () => void; dispose: () => void } {
  let disposed = false;
  let generation = 0;
  let timer: unknown;
  let startedAt = 0;
  let pendingInitial: "mount" | "manual" | null = initialTrigger;

  const check = async (trigger: TrackTrigger, currentGeneration: number) => {
    if (disposed || currentGeneration !== generation || isHidden()) return;
    if (now() - startedAt >= POLL_PAUSE_AFTER_MS) {
      await onTrack("pause");
      return;
    }
    const outcome = await onTrack(trigger);
    if (disposed || currentGeneration !== generation || isHidden() || outcome === "stop") return;
    const nextTrigger: TrackTrigger = outcome === "busy" ? trigger : "poll";
    timer = schedule(() => {
      timer = undefined;
      void check(nextTrigger, currentGeneration);
    }, pollDelayMs(now() - startedAt));
  };

  const onVisibilityChange = () => {
    if (disposed) return;
    generation += 1;
    if (timer !== undefined) {
      cancel(timer);
      timer = undefined;
    }
    if (!isHidden()) {
      const trigger: TrackTrigger = pendingInitial ?? "visible";
      pendingInitial = null;
      startedAt = now();
      void check(trigger, generation);
    }
  };

  const dispose = () => {
    disposed = true;
    generation += 1;
    if (timer !== undefined) {
      cancel(timer);
      timer = undefined;
    }
  };

  return { onVisibilityChange, dispose };
}

/** Single-shot project read used by the card instead of holding a 5 s wait_for_*_project call. */
export function projectReadToolCall(projectType: ReadableProjectType, id: string): {
  name: `get_${ReadableProjectType}_project`;
  arguments: { id: string };
} {
  return {
    name: `get_${projectType}_project`,
    arguments: { id },
  };
}

export function validCreditShortfall(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null;
}

/** create_credit_checkout requires credit_shortfall >= 1; round positive fractional shortfalls up. */
export function creditCheckoutArguments(shortfall: unknown): { credit_shortfall?: number } {
  const valid = validCreditShortfall(shortfall);
  return valid !== null ? { credit_shortfall: Math.ceil(valid) } : {};
}
