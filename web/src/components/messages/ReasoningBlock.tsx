/**
 * Reasoning / thinking display.
 * Zero container. Label is the click target — 12px sans regular,
 * pulsing while it streams. Expanded body uses a 1px left rail (blockquote
 * convention) instead of an indent.
 */

import { memo, useState } from "react";

import { Collapse } from "@/components/ui/collapse";
import { cn } from "@/utils/cn";

interface ReasoningBlockProps {
  content: string;
  isStreaming?: boolean | undefined;
  durationMs?: number | undefined;
}

function formatElapsed(ms: number): string {
  const secs = Math.max(0.1, ms / 1000);
  if (secs < 60) return `${secs.toFixed(1)}s`;
  const roundedSecs = Math.round(secs);
  const mins = Math.floor(roundedSecs / 60);
  const rem = roundedSecs % 60;
  return rem === 0 ? `${mins}m` : `${mins}m ${rem}s`;
}

export const ReasoningBlock = memo(function ReasoningBlock({
  content,
  isStreaming,
  durationMs,
}: ReasoningBlockProps) {
  const [expandedOverride, setExpandedOverride] = useState<boolean | null>(null);

  const expanded = expandedOverride ?? Boolean(isStreaming);
  const label = (
    <span
      className={cn(
        "text-xs text-muted-foreground transition-colors duration-200 group-hover/thinking:text-foreground/80",
        isStreaming && "animate-thinking",
      )}
    >
      {isStreaming
        ? "Thinking…"
        : durationMs != null
          ? `Thought for ${formatElapsed(durationMs)}`
          : "Thought"}
    </span>
  );

  // Nothing to open, or not yet.
  if (!content) return <div>{label}</div>;

  return (
    <div className="group/thinking">
      <button
        type="button"
        className="block cursor-pointer rounded-sm text-left select-none focus-visible:ring-1 focus-visible:ring-ring focus-visible:outline-none focus-visible:ring-inset"
        aria-expanded={expanded}
        onClick={() => setExpandedOverride(!expanded)}
      >
        {label}
      </button>

      <Collapse open={expanded}>
        <div className="mt-2 border-l border-border pl-3 text-ui leading-relaxed whitespace-pre-wrap text-muted-foreground">
          {content}
        </div>
      </Collapse>
    </div>
  );
});
