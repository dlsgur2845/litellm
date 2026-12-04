/**
 * Why the last session in this tab ended, when the dashboard ended it for the user. Logging out
 * reloads the page and lands on the login page, so a toast shown at that moment is gone before it
 * can be read. The reason is left here for the login page to show instead.
 */
const SESSION_NOTICE_KEY = "litellm_session_notice";

export type SessionNotice = "endedElsewhere";

export function leaveSessionNotice(notice: SessionNotice): void {
  try {
    sessionStorage.setItem(SESSION_NOTICE_KEY, notice);
  } catch {
    // sessionStorage may be unavailable
  }
}

/** Reads the notice once: the next call returns null. */
export function takeSessionNotice(): SessionNotice | null {
  try {
    const notice = sessionStorage.getItem(SESSION_NOTICE_KEY);
    sessionStorage.removeItem(SESSION_NOTICE_KEY);
    return notice === "endedElsewhere" ? notice : null;
  } catch {
    return null;
  }
}
