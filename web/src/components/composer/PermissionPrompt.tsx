/**
 * Tool permission prompt panel mounted above the input area, or under the
 * transcript dialog's body while that dialog covers the chat.
 *
 * Per-tool differences live in the icon, the title sentence and how the
 * payload is typeset; the shell never changes.
 */

import { SquareCode, Terminal } from "lucide-react";
import { type KeyboardEvent, memo } from "react";

import { toolLabel } from "@/components/messages/toolArgs";
import { TOOL_ICON } from "@/components/messages/toolIcons";
import { Button } from "@/components/ui/button";
import type { PermissionRequest } from "@/types";
import { cn } from "@/utils/cn";

const TOOL_TITLE: Record<string, string> = {
  bash: "Run this command?",
  read: "Read this file?",
  write: "Write this file?",
  edit: "Edit this file?",
  webfetch: "Fetch this page?",
  websearch: "Run this search?",
};

interface PermissionPromptProps {
  request: PermissionRequest;
  onDecide: (decision: "allow" | "deny") => void;
  permissionCount?: number | undefined;
  submittingDecision?: "allow" | "deny" | null | undefined;
  error?: string | null | undefined;
}

/**
 * A tray holding the exact thing being approved. Fill only, no hairline: this
 * is the one place a code surface sits inside an already-outlined card, and two
 * nested borders is what makes a panel read as a box in a box. Elsewhere
 * (CodeBlock, ToolSurface, EditDiff) it sits bare on the message background and
 * keeps its hairline.
 *
 * A command is code and can run long. A query is prose, not code. Anything else
 * is one identifier (path, URL) or an MCP tool's JSON arguments, which have to
 * wrap whole, since an ellipsis would eat the part the decision turns on.
 */
function Payload({ toolName, preview }: { toolName: string; preview: string }) {
  const isCommand = toolName === "bash";
  const isQuery = toolName === "websearch";

  return (
    <div
      className={cn(
        "rounded-md bg-code px-3 py-2 leading-normal text-foreground/80",
        isQuery ? "text-ui" : "font-mono text-xs",
        isCommand &&
          "scrollbar-subtle max-h-24 overflow-y-auto wrap-break-word whitespace-pre-wrap",
        !isCommand && !isQuery && "break-all",
      )}
    >
      {isCommand && <span className="text-muted-foreground/40 select-none">$ </span>}
      {isQuery ? `“${preview}”` : preview}
    </div>
  );
}

export const PermissionPrompt = memo(function PermissionPrompt({
  request,
  onDecide,
  permissionCount = 1,
  submittingDecision = null,
  error = null,
}: PermissionPromptProps) {
  const isSubmitting = submittingDecision !== null;

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Escape") {
      // Escape answers the prompt when focus is inside it, without closing a dialog around it.
      event.preventDefault();
      event.stopPropagation();
      if (!isSubmitting) {
        onDecide("deny");
      }
    }
  };

  const Icon = TOOL_ICON[request.tool_name] ?? Terminal;
  // Other tools, such as MCP tools, are named in the title: their preview is only their arguments.
  const title = TOOL_TITLE[request.tool_name] ?? `Run ${toolLabel(request.tool_name)}?`;

  return (
    <div className="mx-auto max-w-4xl px-5 pt-3 pb-1 max-md:max-w-none max-md:px-3 max-md:pt-2">
      {/* oxlint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- the prompt handles Escape while focus is inside it */}
      <div
        key={request.request_id}
        role="region"
        aria-label="Tool permission request"
        aria-live="polite"
        aria-busy={isSubmitting || undefined}
        tabIndex={-1}
        onKeyDown={handleKeyDown}
        className="flex animate-fade-in-up flex-col gap-3 rounded-lg bg-card px-3.5 py-3 shadow-card focus:outline-none"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            {/* Gives the header row enough weight to hold its end of the panel,
                and says which tool is asking. */}
            <span className="grid size-6 shrink-0 place-items-center rounded-md bg-primary/10 text-primary">
              <Icon className="size-3.5" aria-hidden="true" />
            </span>
            <span className="shrink-0 text-sm font-medium text-foreground/90">{title}</span>
            {/* A subagent's call names the agent asking, as the TUI does, and a
                call made by code names the script, as its row is titled. */}
            {(request.agent || request.script) && (
              <span className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground">
                {request.agent && <span className="min-w-0 truncate">agent: {request.agent}</span>}
                {request.agent && request.script && <span aria-hidden="true">·</span>}
                {request.script && (
                  <>
                    <SquareCode className="size-3 shrink-0" aria-hidden="true" />
                    <span className="min-w-0 truncate">{request.script}</span>
                  </>
                )}
              </span>
            )}
          </div>
          {permissionCount > 1 && (
            <span className="shrink-0 rounded-full border border-border bg-muted/60 px-2 py-0.5 text-2xs font-medium text-muted-foreground tabular-nums">
              1 of {permissionCount}
            </span>
          )}
        </div>

        {request.preview && <Payload toolName={request.tool_name} preview={request.preview} />}

        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-xs text-muted-foreground">
            Denying stops the current turn and cancels pending requests.
          </p>
          <div className="ml-auto flex shrink-0 items-center gap-1.5">
            <Button
              variant="destructive"
              size="sm"
              className="border-destructive/25 text-xs"
              disabled={isSubmitting}
              onClick={() => onDecide("deny")}
            >
              {submittingDecision === "deny" ? "Sending..." : "Deny & stop"}
            </Button>
            <Button
              size="sm"
              className="text-xs"
              disabled={isSubmitting}
              onClick={() => onDecide("allow")}
            >
              {submittingDecision === "allow" ? "Sending..." : "Allow"}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
});
