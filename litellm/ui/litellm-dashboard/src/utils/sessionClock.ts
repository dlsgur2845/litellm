import { jwtDecode } from "jwt-decode";

const CLOCK_SKEW_KEY = "litellm_session_clock_skew_seconds";

export type SessionTiming = {
  /** Server time (unix seconds) at which the session runs out. */
  expiresAt: number;
  /** The full lifetime the server gives a session, or null for a token minted before the claim existed. */
  duration: number | null;
};

export function sessionTiming(token: string | null): SessionTiming | null {
  if (!token) return null;
  try {
    const claims = jwtDecode<{ exp?: unknown; session_duration_seconds?: unknown }>(token);
    if (typeof claims.exp !== "number") return null;
    const duration = claims.session_duration_seconds;
    return { expiresAt: claims.exp, duration: typeof duration === "number" && duration > 0 ? duration : null };
  } catch {
    return null;
  }
}

const browserNowSeconds = () => Math.floor(Date.now() / 1000);

/**
 * Seconds this browser's clock runs ahead of the server's. A session's expiry is a server time, so
 * every "has it run out" decision goes through serverNowSeconds() instead of the raw browser clock.
 */
export function clockSkewSeconds(): number {
  try {
    const stored = Number(sessionStorage.getItem(CLOCK_SKEW_KEY));
    return Number.isFinite(stored) ? stored : 0;
  } catch {
    return 0;
  }
}

export function serverNowSeconds(): number {
  return browserNowSeconds() - clockSkewSeconds();
}

/**
 * Call with a token the server issued just now: it was issued at `exp - duration` on the server's
 * clock, which is "now" on ours, so the difference is the skew.
 */
export function recordClockSkew(freshToken: string): void {
  const timing = sessionTiming(freshToken);
  if (!timing || timing.duration === null) return;
  try {
    sessionStorage.setItem(CLOCK_SKEW_KEY, String(browserNowSeconds() - (timing.expiresAt - timing.duration)));
  } catch {
    // sessionStorage may be unavailable
  }
}

export function secondsUntilExpiry(timing: SessionTiming): number {
  return timing.expiresAt - serverNowSeconds();
}
