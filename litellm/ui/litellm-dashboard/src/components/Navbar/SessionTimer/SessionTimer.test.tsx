import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/http/client";
import { storeLoginToken } from "@/utils/cookieUtils";
import { SessionTimer } from "./SessionTimer";
import type { SessionWatchDeps } from "./useSessionWatch";

const SESSION_SECONDS = 1200;
const SERVER_START = Date.parse("2026-01-01T00:00:00Z") / 1000;

const base64Url = (value: object) =>
  btoa(JSON.stringify(value)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

/** A session JWT as the server mints it at `issuedAt` (server clock) for the session key `key`. */
const sessionJwt = (issuedAt: number, key = "sk-session", duration = SESSION_SECONDS) =>
  `${base64Url({ alg: "HS256" })}.${base64Url({
    key,
    exp: issuedAt + duration,
    session_duration_seconds: duration,
  })}.signature`;

const fakeDeps = (overrides: Partial<SessionWatchDeps> = {}): SessionWatchDeps => ({
  renewSession: vi.fn(async () => ({ token: sessionJwt(Math.floor(Date.now() / 1000)) })),
  revokeAndClear: vi.fn(async () => {
    sessionStorage.removeItem("token");
  }),
  goToLogin: vi.fn(),
  ...overrides,
});

const advance = (seconds: number) => act(() => vi.advanceTimersByTimeAsync(seconds * 1000));
const countdown = () => screen.getByRole("timer").textContent;

describe("SessionTimer", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(SERVER_START * 1000);
    sessionStorage.clear();
    storeLoginToken(sessionJwt(SERVER_START));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders nothing without a session", () => {
    sessionStorage.clear();
    const { container } = render(<SessionTimer deps={fakeDeps()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("counts down the time left on the session", async () => {
    render(<SessionTimer deps={fakeDeps()} />);
    expect(countdown()).toBe("Logs out in 20:00");

    await advance(75);

    expect(countdown()).toBe("Logs out in 18:45");
  });

  it("leaves the session alone when the user is active with more than half of it left", async () => {
    const deps = fakeDeps();
    render(<SessionTimer deps={deps} />);

    await advance(SESSION_SECONDS / 2 - 1);
    fireEvent.keyDown(window, { key: "a" });
    fireEvent.click(document.body);
    await advance(0);

    expect(deps.renewSession).not.toHaveBeenCalled();
  });

  it.each([
    ["keydown", () => fireEvent.keyDown(window, { key: "a" })],
    ["click", () => fireEvent.click(document.body)],
    ["touchstart", () => fireEvent.touchStart(document.body)],
    ["scroll inside a nested container", () => fireEvent.scroll(document.body)],
  ])("renews on %s once half of the session is left, and restarts the countdown", async (_name, activity) => {
    const deps = fakeDeps();
    render(<SessionTimer deps={deps} />);

    await advance(SESSION_SECONDS / 2);
    activity();
    await advance(1);

    expect(deps.renewSession).toHaveBeenCalledTimes(1);
    expect(deps.renewSession).toHaveBeenCalledWith("sk-session", sessionJwt(SERVER_START));
    expect(sessionStorage.getItem("token")).toBe(sessionJwt(SERVER_START + SESSION_SECONDS / 2));
    expect(countdown()).toBe("Logs out in 19:59");
  });

  it("does not renew on mouse movement alone", async () => {
    const deps = fakeDeps();
    render(<SessionTimer deps={deps} />);

    await advance(SESSION_SECONDS / 2 + 60);
    fireEvent.mouseMove(document.body);
    await advance(0);

    expect(deps.renewSession).not.toHaveBeenCalled();
  });

  it("keeps the session after a passing failure and waits ten seconds before trying again", async () => {
    const deps = fakeDeps({
      renewSession: vi.fn(async () => {
        throw new ApiError("upstream unavailable", 503, null);
      }),
    });
    render(<SessionTimer deps={deps} />);

    await advance(SESSION_SECONDS / 2);
    fireEvent.click(document.body);
    await advance(9);
    fireEvent.click(document.body);
    await advance(0);
    expect(deps.renewSession).toHaveBeenCalledTimes(1);

    await advance(1);
    fireEvent.click(document.body);
    await advance(0);

    expect(deps.renewSession).toHaveBeenCalledTimes(2);
    expect(deps.goToLogin).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("token")).toBe(sessionJwt(SERVER_START));
  });

  it("drops the session and goes to login when the server rejects the renewal with 401", async () => {
    const deps = fakeDeps({
      renewSession: vi.fn(async () => {
        throw new ApiError("Invalid proxy server token passed", 401, null);
      }),
    });
    render(<SessionTimer deps={deps} />);

    await advance(SESSION_SECONDS / 2);
    fireEvent.click(document.body);
    await advance(0);

    expect(sessionStorage.getItem("token")).toBeNull();
    expect(deps.goToLogin).toHaveBeenCalledTimes(1);
  });

  it("revokes the session and goes to login when it runs out with no activity", async () => {
    const deps = fakeDeps();
    render(<SessionTimer deps={deps} />);

    await advance(SESSION_SECONDS - 1);
    expect(deps.revokeAndClear).not.toHaveBeenCalled();

    await advance(1);

    expect(deps.renewSession).not.toHaveBeenCalled();
    expect(deps.revokeAndClear).toHaveBeenCalledWith("sk-session");
    expect(deps.goToLogin).toHaveBeenCalledTimes(1);
  });

  it("warns in the last minute and closes the warning once the session is extended", async () => {
    const deps = fakeDeps();
    render(<SessionTimer deps={deps} />);

    await advance(SESSION_SECONDS - 61);
    expect(screen.queryByText("Session expiring")).not.toBeInTheDocument();

    await advance(1);
    expect(screen.getByText("Session expiring")).toBeInTheDocument();

    // The dialog's own button: clicking it is not counted twice as activity plus a manual renewal.
    fireEvent.click(screen.getAllByRole("button", { name: "Extend session" }).at(-1)!);
    await advance(0);

    // Closed by the renewal itself, without waiting for the next tick of the countdown.
    expect(deps.renewSession).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Session expiring")).not.toBeInTheDocument();

    await advance(1);
    expect(countdown()).toBe("Logs out in 19:59");
  });

  it("warns ten seconds before the end of a session no longer than a minute", async () => {
    sessionStorage.clear();
    storeLoginToken(sessionJwt(SERVER_START, "sk-session", 60));
    render(<SessionTimer deps={fakeDeps({ renewSession: vi.fn(() => new Promise<{ token: string }>(() => {})) })} />);

    await advance(49);
    expect(screen.queryByText("Session expiring")).not.toBeInTheDocument();

    await advance(1);
    expect(screen.getByText("Session expiring")).toBeInTheDocument();
  });

  it("logs out from the warning dialog", async () => {
    const deps = fakeDeps();
    render(<SessionTimer deps={deps} />);
    await advance(SESSION_SECONDS - 30);

    fireEvent.click(screen.getByRole("button", { name: "Log out" }));
    await advance(0);

    expect(deps.revokeAndClear).toHaveBeenCalledWith("sk-session");
    expect(deps.goToLogin).toHaveBeenCalledTimes(1);
  });

  it("disables the header button for ten seconds after a manual extension", async () => {
    const deps = fakeDeps();
    render(<SessionTimer deps={deps} />);
    const extend = screen.getByRole("button", { name: "Extend session" });

    fireEvent.click(extend);
    await advance(1);
    expect(deps.renewSession).toHaveBeenCalledTimes(1);
    expect(extend).toBeDisabled();

    await advance(9);
    expect(extend).toBeEnabled();
  });

  it("counts down on the server's clock when the browser's clock is ahead", async () => {
    sessionStorage.clear();
    // The browser thinks it is 5 minutes later than the server that just issued the token.
    vi.setSystemTime((SERVER_START + 300) * 1000);
    storeLoginToken(sessionJwt(SERVER_START));
    const deps = fakeDeps();

    render(<SessionTimer deps={deps} />);

    expect(countdown()).toBe("Logs out in 20:00");
    await advance(SESSION_SECONDS - 1);
    expect(deps.revokeAndClear).not.toHaveBeenCalled();
  });

  describe("across tabs", () => {
    const otherTab = () => new BroadcastChannel("session-token");

    it("adopts a renewal another tab made for the same session", async () => {
      render(<SessionTimer deps={fakeDeps()} />);
      await advance(600);
      const renewed = sessionJwt(SERVER_START + 600);
      const channel = otherTab();

      channel.postMessage({ type: "token-refreshed", token: renewed });
      await advance(1);
      channel.close();

      expect(sessionStorage.getItem("token")).toBe(renewed);
      expect(countdown()).toBe("Logs out in 19:59");
    });

    it("ignores a renewal broadcast for another account's session", async () => {
      render(<SessionTimer deps={fakeDeps()} />);
      await advance(600);
      const channel = otherTab();

      channel.postMessage({ type: "token-refreshed", token: sessionJwt(SERVER_START + 600, "sk-someone-else") });
      await advance(1);
      channel.close();

      expect(sessionStorage.getItem("token")).toBe(sessionJwt(SERVER_START));
      expect(countdown()).toBe("Logs out in 09:59");
    });
  });
});
