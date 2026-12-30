type UiError =
  | "bridge_connection" | "bridge_transport"
  | "result_missing" | "result_missing_download" | "result_unsafe_download"
  | "media_load" | "media_network" | "media_decode" | "media_unsupported"
  | "download_rejected" | "download_failed" | "fullscreen_rejected" | "fullscreen_failed"
  | "runtime_error" | "unhandled_rejection" | "render_error" | "checkout_fallback";

type ResultEvent = "preview_loaded" | "playback_started" | "download_requested";
type ResultProperties = {
  event: ResultEvent;
  project_id: string;
  project_type: "image" | "video" | "audio";
  output_id: string;
};
type ErrorContext = { client?: "chatgpt" | "claude" | "other"; project_type?: ResultProperties["project_type"] };

const endpoint = `${new URL(import.meta.env.BASE_URL).origin}/app/events`;
let eventsSent = 0;
const resultsSent = new Set<string>();
const errorContext: ErrorContext = {};

/** Record which host shows the card and the kind of project on it. Error reports carry both as fixed values, never the host's own text. */
export function setErrorContext(projectType: string, hostName = ""): void {
  errorContext.project_type = projectType === "image" || projectType === "video" || projectType === "audio" ? projectType : undefined;
  errorContext.client = /claude|anthropic/i.test(hostName) ? "claude"
    : "openai" in window || /chatgpt|openai/i.test(hostName) ? "chatgpt"
    : hostName ? "other" : undefined;
}

export function captureUiError(error: UiError): void {
  // Bound error loops. Analytics must never interrupt the app or expose content.
  if (eventsSent >= 100) return;
  eventsSent += 1;
  sendEvent({ error, ...errorContext });
}

export async function captureUiResult(event: ResultEvent, projectId: string, projectType: ResultProperties["project_type"], outputUrl: string): Promise<void> {
  try {
    if (resultsSent.size >= 100) return;
    // Signed queries rotate; hash the stable output path without transmitting its filename or URL.
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(new URL(outputUrl).pathname));
    const outputId = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
    const key = JSON.stringify([event, projectId, projectType, outputId]);
    if (resultsSent.has(key) || resultsSent.size >= 100) return;
    resultsSent.add(key);
    sendEvent({ event, project_id: projectId, project_type: projectType, output_id: outputId });
  } catch {
    // Optional analytics must never interrupt media or downloads.
  }
}

function sendEvent(properties: ({ error: UiError } & ErrorContext) | ResultProperties): void {
  try {
    void fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "text/plain" },
      body: JSON.stringify(properties),
      credentials: "omit",
      referrerPolicy: "no-referrer",
      keepalive: true,
    }).catch(() => undefined);
  } catch {
    // Best effort, including sandbox restrictions and synchronous fetch errors.
  }
}
