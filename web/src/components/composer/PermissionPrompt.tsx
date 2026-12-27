/**
 * Tool permission prompt panel mounted above the input area, or under the
 * transcript dialog's body while that dialog covers the chat.
 *
 * Per-tool differences live in the icon, the title sentence and how the
 * payload is typeset; the shell never changes.
 */

import { SquareCode, Terminal } from "lucide-react";
import { type KeyboardEvent, memo, useState } from "react";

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
  /** Rejects when the decision could not be sent. */
  onDecide: (decision: "allow" | "deny") => Promise<void>;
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

/**
 * One request's prompt; key it by `request_id`. It never takes focus: the user
 * may be typing, and a key meant for the composer must not answer it.
 */
export const PermissionPrompt = memo(function PermissionPrompt({
  request,
  onDecide,
}: PermissionPromptProps) {
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const decide = async (decision: "allow" | "deny") => {
    setSending(true);
    setError(null);
    try {
      // Once sent, the buttons stay disabled until permission_resolved removes the prompt.
      await onDecide(decision);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to send the decision");
      setSending(false);
    }
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key !== "Escape" || sending) return;
    // Escape answers the prompt; it does not also close a dialog around it.
    event.preventDefault();
    event.stopPropagation();
    void decide("deny");
  };

  const Icon = TOOL_ICON[request.tool_name] ?? Terminal;
  // Other tools, such as MCP tools, are named in the title: their preview is only their arguments.
  const title = TOOL_TITLE[request.tool_name] ?? `Run ${toolLabel(request.tool_name)}?`;

  return (
    <div className="mx-auto max-w-4xl px-5 pt-3 pb-1 max-md:max-w-none max-md:px-3 max-md:pt-2">
      {/* oxlint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- Escape on one of its buttons denies */}
      <section
        aria-label="Tool permission request"
        onKeyDown={handleKeyDown}
        className="flex animate-fade-in-up flex-col gap-3 rounded-lg bg-card px-3.5 py-3 shadow-card"
      >
        <div className="flex items-center gap-2">
          {/* Gives the header row enough weight to hold its end of the panel,
              and says which tool is asking. */}
          <span className="grid size-6 shrink-0 place-items-center rounded-md bg-primary/10 text-primary">
            <Icon className="size-3.5" aria-hidden="true" />
          </span>
          {/* Announced by screen readers, since the prompt does not take focus. */}
          <span role="alert" className="shrink-0 text-sm text-foreground/90">
            {title}
          </span>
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

        {request.preview && <Payload toolName={request.tool_name} preview={request.preview} />}

        {error && (
          <p role="alert" className="text-xs text-destructive">
            {error}
          </p>
        )}

        <div className="flex items-center justify-end gap-1">
          <Button
            size="sm"
            className="text-xs"
            disabled={sending}
            onClick={() => void decide("allow")}
          >
            Allow
          </Button>
          <Button
            variant="secondary"
            size="sm"
            className="text-xs font-normal"
            disabled={sending}
            onClick={() => void decide("deny")}
          >
            Deny & stop
            {/* No color of its own: it inherits the label's. */}
            <span className="text-2xs tracking-wider uppercase" aria-hidden="true">
              esc
            </span>
          </Button>
        </div>
      </section>
    </div>
  );
});
