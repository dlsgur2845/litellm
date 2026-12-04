"use client";

import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/cva.config";
import { RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";
import { useSessionWatch, type SessionWatchDeps } from "./useSessionWatch";

const formatRemaining = (seconds: number): string =>
  `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;

/**
 * The session countdown in the header, its "extend" button, and the dialog that warns right
 * before the session runs out. Mount once per page: it owns the activity listeners and the timer.
 */
export function SessionTimer({ className, deps }: { className?: string; deps?: SessionWatchDeps }) {
  const { t } = useTranslation();
  const { secondsLeft, warningOpen, renewing, cooldown, renew, extend, logout } = useSessionWatch(deps);

  if (secondsLeft === null) return null;
  const remaining = formatRemaining(secondsLeft);

  return (
    <>
      <div className={cn("flex shrink-0 items-center gap-1", className)}>
        <span
          role="timer"
          aria-label={t("sessionTimer.remainingLabel", { time: remaining })}
          className={cn(
            "rounded-md border border-border bg-muted px-2 py-1 font-mono text-xs tabular-nums text-muted-foreground",
            secondsLeft < 60 && "border-destructive/40 text-destructive",
          )}
        >
          {t("sessionTimer.remaining", { time: remaining })}
        </span>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          onClick={renew}
          disabled={cooldown || renewing}
          aria-label={t("sessionTimer.extend")}
          title={cooldown ? t("sessionTimer.cooldown") : t("sessionTimer.extend")}
        >
          <RefreshCw className={cn(renewing && "animate-spin")} />
        </Button>
      </div>

      <AlertDialog open={warningOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("sessionTimer.warning.title")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("sessionTimer.warning.description", { time: remaining })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <Button type="button" variant="outline" onClick={logout}>
              {t("sessionTimer.warning.logout")}
            </Button>
            <Button type="button" onClick={extend} disabled={renewing}>
              {t("sessionTimer.extend")}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
