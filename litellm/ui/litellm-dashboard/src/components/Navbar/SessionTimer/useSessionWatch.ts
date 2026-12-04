import { useCallback, useEffect, useRef, useState } from "react";
import { revokeSessionAndClearClientState } from "@/app/(dashboard)/hooks/useLogout";
import { redirectToLogin } from "@/app/(dashboard)/hooks/redirectToLogin";
import { sessionRefreshCall } from "@/components/networking";
import { ApiError } from "@/lib/http/client";
import { clearTokenCookies, getCookie, storeLoginToken } from "@/utils/cookieUtils";
import { decodeToken } from "@/utils/jwtUtils";
import { secondsUntilExpiry, sessionTiming, type SessionTiming } from "@/utils/sessionClock";

/** Used for a session token minted before the server stamped its lifetime into the token. */
const FALLBACK_SESSION_SECONDS = 60 * 60;
/** Spaces out retries when a renewal fails, and keeps a burst of scroll events to one request. */
const MIN_AUTO_REFRESH_INTERVAL_MS = 10_000;
export const MANUAL_REFRESH_COOLDOWN_MS = 10_000;
/**
 * A duplicated tab starts with a copy of this tab's sessionStorage, so two tabs can share one
 * session. A renewal in one is broadcast so the other counts down to the same expiry.
 */
const SESSION_CHANNEL = "session-token";
const ACTIVITY_EVENTS = ["keydown", "click", "touchstart"] as const;

type TokenRefreshedMessage = { type: "token-refreshed"; token: string };

const sessionLifetime = (timing: SessionTiming) => timing.duration ?? FALLBACK_SESSION_SECONDS;
/** The warning opens a minute before the end, or ten seconds before for sessions shorter than that. */
const warningThreshold = (timing: SessionTiming) => (sessionLifetime(timing) > 60 ? 60 : 10);
const sessionKey = (token: string | null): string | null => decodeToken(token)?.key ?? null;

/** The hook's side effects on the server and the browser's location, injectable for tests. */
export type SessionWatchDeps = {
  renewSession: (sessionKey: string, token: string) => Promise<{ token: string }>;
  revokeAndClear: (sessionKey: string | null) => Promise<void>;
  goToLogin: () => void;
};

const DEFAULT_DEPS: SessionWatchDeps = {
  renewSession: (sessionKey, token) => sessionRefreshCall(sessionKey, token),
  revokeAndClear: (sessionKey) => revokeSessionAndClearClientState(sessionKey),
  goToLogin: () => redirectToLogin(),
};

export type SessionWatch = {
  /** Whole seconds until the session runs out on the server's clock, or null when there is no session. */
  secondsLeft: number | null;
  warningOpen: boolean;
  renewing: boolean;
  cooldown: boolean;
  /** The header button: renews, then stays disabled for MANUAL_REFRESH_COOLDOWN_MS. */
  renew: () => void;
  /** The warning dialog's button: renews with no cooldown, since the session is about to end. */
  extend: () => void;
  logout: () => void;
};

/**
 * Sliding session, the same rules as the Open WebUI fork this deployment runs beside.
 *
 * - A keydown, click, touch or scroll while half or less of the session's lifetime is left renews
 *   it. Mouse movement alone does not count, and nothing is renewed without activity.
 * - The countdown runs on the server's clock (see sessionClock), and at zero the session is revoked
 *   and the browser sent to sign in.
 * - Only a 401 from a renewal ends the session; any other failure leaves it to be retried.
 */
export function useSessionWatch(deps: SessionWatchDeps = DEFAULT_DEPS): SessionWatch {
  const { renewSession, revokeAndClear, goToLogin } = deps;
  const tokenRef = useRef<string | null>(null);
  const refreshInFlight = useRef<Promise<void> | null>(null);
  const lastAutoRefreshAttempt = useRef(0);
  const channelRef = useRef<BroadcastChannel | null>(null);
  const [secondsLeft, setSecondsLeft] = useState<number | null>(null);
  const [warningOpen, setWarningOpen] = useState(false);
  const [renewing, setRenewing] = useState(false);
  const [cooldown, setCooldown] = useState(false);

  const adoptToken = useCallback((token: string) => {
    storeLoginToken(token);
    tokenRef.current = token;
    setWarningOpen(false);
  }, []);

  const endSession = useCallback(async () => {
    await revokeAndClear(sessionKey(tokenRef.current));
    goToLogin();
  }, [revokeAndClear, goToLogin]);

  /** Every caller (activity, the header button, the warning dialog) shares one request. */
  const refresh = useCallback((): Promise<void> => {
    if (refreshInFlight.current) return refreshInFlight.current;
    const token = tokenRef.current;
    const key = sessionKey(token);
    if (!token || !key) return Promise.resolve();

    setRenewing(true);
    refreshInFlight.current = renewSession(key, token)
      .then(({ token: renewed }) => {
        adoptToken(renewed);
        const message: TokenRefreshedMessage = { type: "token-refreshed", token: renewed };
        channelRef.current?.postMessage(message);
      })
      .catch((error: unknown) => {
        if (error instanceof ApiError && error.status === 401) {
          clearTokenCookies();
          goToLogin();
        }
      })
      .finally(() => {
        refreshInFlight.current = null;
        setRenewing(false);
      });
    return refreshInFlight.current;
  }, [adoptToken, renewSession, goToLogin]);

  useEffect(() => {
    tokenRef.current = getCookie("token");

    const onActivity = () => {
      const timing = sessionTiming(tokenRef.current);
      if (!timing) return;
      const left = secondsUntilExpiry(timing);
      if (left <= 0 || left > Math.floor(sessionLifetime(timing) / 2)) return;
      const now = Date.now();
      if (refreshInFlight.current || now - lastAutoRefreshAttempt.current < MIN_AUTO_REFRESH_INTERVAL_MS) return;
      lastAutoRefreshAttempt.current = now;
      void refresh();
    };

    ACTIVITY_EVENTS.forEach((event) => window.addEventListener(event, onActivity));
    // capture, so scrolling inside a nested container (a table, the sidebar) counts too
    window.addEventListener("scroll", onActivity, true);

    if (typeof BroadcastChannel !== "undefined") {
      const channel = new BroadcastChannel(SESSION_CHANNEL);
      channel.onmessage = (event: MessageEvent<TokenRefreshedMessage>) => {
        const incoming = event.data;
        const ownKey = sessionKey(tokenRef.current);
        // Another tab of this browser may hold a different account's session; take only our own.
        if (incoming?.type === "token-refreshed" && ownKey !== null && sessionKey(incoming.token) === ownKey) {
          adoptToken(incoming.token);
        }
      };
      channelRef.current = channel;
    }

    const tick = () => {
      const timing = sessionTiming(tokenRef.current);
      if (!timing) {
        setSecondsLeft(null);
        return;
      }
      const left = secondsUntilExpiry(timing);
      if (left <= 0) {
        window.clearInterval(interval);
        void endSession();
        return;
      }
      setSecondsLeft(left);
      const visible = document.visibilityState === "visible";
      setWarningOpen((open) => (left <= warningThreshold(timing) ? open || visible : false));
    };
    const interval = window.setInterval(tick, 1000);
    tick();

    return () => {
      window.clearInterval(interval);
      ACTIVITY_EVENTS.forEach((event) => window.removeEventListener(event, onActivity));
      window.removeEventListener("scroll", onActivity, true);
      channelRef.current?.close();
      channelRef.current = null;
    };
  }, [adoptToken, endSession, refresh]);

  const renew = useCallback(() => {
    if (cooldown) return;
    setCooldown(true);
    window.setTimeout(() => setCooldown(false), MANUAL_REFRESH_COOLDOWN_MS);
    void refresh();
  }, [cooldown, refresh]);

  const extend = useCallback(() => {
    void refresh();
  }, [refresh]);

  const logout = useCallback(() => {
    void endSession();
  }, [endSession]);

  return { secondsLeft, warningOpen, renewing, cooldown, renew, extend, logout };
}
