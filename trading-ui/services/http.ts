/**
 * The single HTTP boundary for the app (UI_ARCHITECTURE §4).
 *
 * All requests originate here. Providers call services; components never call
 * fetch() directly. Relative URLs only — an absolute http://localhost:8000 breaks
 * on the production server, which proxies /api and /auth through nginx.
 */

/** Parsed JSON body of a backend response. Shapes are declared per service. */
export type Json = Record<string, unknown>;

/**
 * GET + parse JSON. Returns null ONLY on network failure or unparseable body.
 *
 * The body is returned even when the response is not OK — deliberately. The
 * backend signals real states through the payload (`status: "engine_down"`,
 * `status: "last_session"`, `detail: ...`), and every poller migrated in Phase 3
 * parsed the body unconditionally. Dropping non-OK bodies here would hide
 * engine-down from the strike table and swallow error details in the health
 * panels. Consumers key off the payload's own `status` / `detail`.
 *
 * Null means "no fresh value this cycle" — callers keep their last known state,
 * which is what each poller already did in its catch block. It is not a
 * fallback/retry path and it never invents a value.
 */
export class RequestTimeout extends Error {}

export async function getJson<T>(
  url: string,
  opts: { timeoutMs?: number } = {},
): Promise<T | null> {
  try {
    const signal = opts.timeoutMs ? AbortSignal.timeout(opts.timeoutMs) : undefined;
    const res = await fetch(url, { signal });
    return (await res.json()) as T;
  } catch (e) {
    // Surface a timeout distinctly — the Validation panel renders "Request timed
    // out" differently from a plain connection failure, and that distinction is
    // real operator information.
    if (e instanceof DOMException && e.name === "TimeoutError") throw new RequestTimeout();
    return null;
  }
}

/**
 * Raw GET — returns the Response for call sites that own bespoke ok/json handling.
 * Services use this to keep component response-handling byte-identical while the
 * URL + method ownership moves here.
 */
export function getRaw(url: string): Promise<Response> {
  return fetch(url);
}

/** POST + parse JSON. Returns the raw Response so callers can read res.ok/status. */
export async function postJson(
  url: string,
  body?: unknown,
): Promise<Response> {
  return fetch(url, {
    method: "POST",
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

/** PUT with JSON body. Returns the raw Response. */
export function putJson(url: string, body?: unknown): Promise<Response> {
  return fetch(url, {
    method: "PUT",
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

/** DELETE. Returns the raw Response. */
export function del(url: string): Promise<Response> {
  return fetch(url, { method: "DELETE" });
}
