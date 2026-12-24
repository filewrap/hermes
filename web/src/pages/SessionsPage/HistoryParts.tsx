import type { ReactNode } from "react";
import { createPortal } from "react-dom";
import { ChevronLeft, ChevronRight, X } from "lucide-react";
import { Button } from "@nous-research/ui/ui/components/button";
import { Spinner } from "@nous-research/ui/ui/components/spinner";
import { useI18n } from "@/i18n";
import { timeAgo } from "@/lib/utils";
import type { SessionInfo, SessionMessage, SessionStoreStats } from "@/lib/api";
import { useDashboardVersion } from "@/v2/dashboardVersion";

export const SESSION_LAYOUT = {
  v1: { desk: "", stats: "", toolbar: "", list: "", workspace: "contents", row: "", rowInner: "",
    titleAndActions: "", actionsDesktop: "", actionsMobile: "" },
  v2: {
    desk: " hv2-session-desk", stats: " hv2-session-stats", toolbar: " hv2-session-toolbar",
    list: " hv2-session-list", workspace: "hv2-session-workspace", row: " hv2-session-row",
    rowInner: " hv2-session-row-inner", titleAndActions: " hv2-session-title-and-actions",
    actionsDesktop: " hv2-session-actions-desktop", actionsMobile: " hv2-session-actions-mobile",
  },
};

export const PAGE_SIZE = 20;

interface SessionsPaginationProps {
  className?: string;
  compact?: boolean;
  onPageChange: (page: number) => void;
  page: number;
  total: number;
}

export function SessionsPagination({
  className,
  compact = false,
  onPageChange,
  page,
  total,
}: SessionsPaginationProps) {
  const { t } = useI18n();
  const pageCount = Math.ceil(total / PAGE_SIZE);

  return (
    <div
      className={`flex items-center ${compact ? "gap-1" : "justify-between pt-2"}${className ? ` ${className}` : ""}`}
    >
      {!compact && (
        <span className="text-xs text-muted-foreground">
          {page * PAGE_SIZE + 1}–{Math.min((page + 1) * PAGE_SIZE, total)}{" "}
          {t.common.of} {total}
        </span>
      )}

      <div className="flex items-center gap-1">
        <Button
          outlined
          size="icon"
          disabled={page === 0}
          onClick={() => onPageChange(page - 1)}
          aria-label={t.sessions.previousPage}
        >
          <ChevronLeft />
        </Button>
        <span className="px-2 text-xs text-muted-foreground">
          {t.common.page} {page + 1} {t.common.of} {pageCount}
        </span>
        <Button
          outlined
          size="icon"
          disabled={(page + 1) * PAGE_SIZE >= total}
          onClick={() => onPageChange(page + 1)}
          aria-label={t.sessions.nextPage}
        >
          <ChevronRight />
        </Button>
      </div>
    </div>
  );
}

interface SessionStatsProps {
  stats: SessionStoreStats | null;
  variantClass: string;
}

export function SessionStats({ stats, variantClass }: SessionStatsProps) {
  if (stats === null) return null;
  return (
    <div className={`flex flex-wrap items-center gap-x-6 gap-y-2 border border-border bg-background-base/40 px-4 py-3${variantClass}`}>
      <div className="flex flex-col">
        <span className="text-lg font-semibold tabular-nums leading-none">
          {stats.total}
        </span>
        <span className="text-xs text-muted-foreground">Total</span>
      </div>
      <div className="flex flex-col">
        <span className="text-lg font-semibold tabular-nums leading-none text-success">
          {stats.active_store}
        </span>
        <span className="text-xs text-muted-foreground">Active in store</span>
      </div>
      <div className="flex flex-col">
        <span className="text-lg font-semibold tabular-nums leading-none">
          {stats.archived}
        </span>
        <span className="text-xs text-muted-foreground">Archived</span>
      </div>
      <div className="flex flex-col">
        <span className="text-lg font-semibold tabular-nums leading-none">
          {stats.messages}
        </span>
        <span className="text-xs text-muted-foreground">Messages</span>
      </div>
      {Object.keys(stats.by_source).length > 0 && (
        <div className="flex flex-col">
          <span className="text-lg font-semibold tabular-nums leading-none">
            {Object.keys(stats.by_source).length}
          </span>
          <span className="text-xs text-muted-foreground">Sources</span>
        </div>
      )}
    </div>
  );
}

interface SessionInspectorHostProps {
  enabled: boolean;
  open: boolean;
  setElement: (el: HTMLDivElement | null) => void;
  onClose: () => void;
}

export function SessionInspectorHost({ enabled, open, setElement, onClose }: SessionInspectorHostProps) {
  if (!enabled || !open) return null;
  return (
    <aside className="hv2-history-inspector" aria-label="Session inspector" tabIndex={-1}>
      <header>
        <h2>Session inspector</h2>
        <Button ghost type="button" size="icon" aria-label="Close session inspector" onClick={onClose}><X /></Button>
      </header>
      <div ref={setElement} className="hv2-session-detail-host" />
    </aside>
  );
}

interface SessionHistoryHeadingProps {
  enabled: boolean;
  isHistory: boolean;
}

export function SessionHistoryHeading({ enabled, isHistory }: SessionHistoryHeadingProps) {
  if (!enabled) return null;
  return <h2>{isHistory ? "Conversation desk" : "Workspace activity"}</h2>;
}

interface SessionTranscriptProps {
  open: boolean;
  inspector?: HTMLDivElement | null;
  session: SessionInfo;
  hasTitle: boolean;
  messages: SessionMessage[] | null;
  error: string | null;
  searchQuery?: string;
  renderMessageList: (messages: SessionMessage[], query: string | undefined) => ReactNode;
}

export function SessionTranscript({
  open, inspector, session, hasTitle, messages, error, searchQuery, renderMessageList,
}: SessionTranscriptProps) {
  const { t } = useI18n();
  const v2 = useDashboardVersion() === "v2";
  if (!open) return null;
  const contents = (
    <>
      {messages === null && !error && (
        <div className="flex items-center justify-center py-8"><Spinner className="text-xl text-primary" /></div>
      )}
      {error && <p className="text-sm text-destructive py-4 text-center">{error}</p>}
      {messages && messages.length === 0 && (
        <p className="text-sm text-muted-foreground py-4 text-center">{t.sessions.noMessages}</p>
      )}
      {messages && messages.length > 0 && renderMessageList(messages, searchQuery)}
    </>
  );
  if (!v2 || !inspector) {
    return <div className="min-w-0 border-t border-border bg-background/50 p-4">{contents}</div>;
  }
  return createPortal(
    <div className="hv2-session-detail">
      <header>
        <span>Saved conversation</span>
        <h3>{hasTitle ? session.title : t.sessions.untitledSession}</h3>
        <p>{session.message_count} {t.common.msgs} · {timeAgo(session.last_active)}</p>
      </header>
      {contents}
    </div>, inspector,
  );
}
