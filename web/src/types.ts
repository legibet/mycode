/** Domain, render, and UI types. The HTTP wire types live in `api.ts`. */

export type Theme = "light" | "dark" | "system";
export type ReasoningEffort =
  | "auto"
  | "none"
  | "minimal"
  | "low"
  | "medium"
  | "high"
  | "xhigh"
  | "max";

export interface LocalConfig {
  provider: string;
  model: string;
  cwd: string;
  reasoningEfforts: Record<string, ReasoningEffort>;
}

export interface SessionSummary {
  id: string;
  title?: string;
  isDraft?: boolean;
  is_running?: boolean;
  created_at?: string;
  updated_at?: string;
}

export interface ToolRuntime {
  pending: boolean;
  output: string;
  finalOutput: string | null;
  metadata: Record<string, unknown> | null;
  isError: boolean;
  /** Live state only: the calls the code of a `python` call made, in the
   * order they started. Their runtimes are keyed by their own ids. */
  calls?: ToolCall[];
}

export type ToolInput = Record<string, unknown>;

export interface ToolCall {
  id: string;
  name: string;
  input: ToolInput;
}

export interface TextBlock {
  type: "text";
  text: string;
  renderKey?: string;
  meta?: Record<string, unknown>;
}

export interface ThinkingBlock {
  type: "thinking";
  text: string;
  renderKey?: string;
  meta?: Record<string, unknown>;
}

export interface ToolUseBlock {
  type: "tool_use";
  id: string;
  name: string;
  input: ToolInput;
  runtime?: ToolRuntime;
  /** Render-only, `python` calls: the calls its code made, as tool rows. */
  children?: ToolUseBlock[];
  /** Render-only, `python` calls: calls made that `children` does not list. */
  omittedChildren?: number;
  renderKey?: string;
  meta?: Record<string, unknown>;
}

export interface ToolResultBlock {
  type: "tool_result";
  tool_use_id: string;
  output: string | null;
  metadata: Record<string, unknown> | null;
  is_error: boolean;
  renderKey?: string;
  meta?: Record<string, unknown>;
}

export interface ImageBlock {
  type: "image";
  data: string;
  mime_type: string;
  name?: string;
  renderKey?: string;
  meta?: Record<string, unknown>;
}

export interface DocumentBlock {
  type: "document";
  data: string;
  mime_type: string;
  name?: string;
  renderKey?: string;
  meta?: Record<string, unknown>;
}

/** Render-only: an automatic compaction inside a turn's work. */
export interface CompactBlock {
  type: "compact";
  renderKey?: string;
  meta?: Record<string, unknown>;
}

export type MessageBlock =
  | TextBlock
  | ThinkingBlock
  | ToolUseBlock
  | ToolResultBlock
  | ImageBlock
  | DocumentBlock
  | CompactBlock;

interface AttachedImageFile {
  id: string;
  kind: "image";
  data: string;
  mime_type: string;
  name: string;
  preview: string; // object URL for thumbnail display
}

interface AttachedDocumentFile {
  id: string;
  kind: "document";
  data: string;
  mime_type: "application/pdf";
  name: string;
}

interface AttachedTextFile {
  id: string;
  kind: "text";
  text: string;
  name: string;
}

/** File attached in the input area, pending send (upload / drag / paste). */
export type AttachedFile = AttachedImageFile | AttachedDocumentFile | AttachedTextFile;

/** Workspace file referenced inline via the composer's @ pill. */
export interface WorkspaceFileReference {
  path: string;
  name: string;
  kind: "text" | "image" | "document";
}

/** What the composer hands over on submit. */
export interface ComposerSubmission {
  text: string;
  workspaceFiles: WorkspaceFileReference[];
}

/**
 * A message handed to a running chat: a steer for its next step boundary or
 * a queued message for its next turn. Holds the composer submission and
 * uploads so it can go back into the composer, and the request input blocks.
 */
export interface PendingInput {
  /** Client-generated; sent as `input_id` and echoed in `meta.input_ids`. */
  id: string;
  submission: ComposerSubmission;
  attachments: AttachedFile[];
  input: Record<string, unknown>[];
  /** Reloaded from a snapshot without the attachments the server holds, so
   * the composer cannot rebuild it. */
  partial?: boolean;
}

export interface PendingInputs {
  steers: PendingInput[];
  queue: PendingInput[];
}

export interface Cost {
  total: number;
  input?: number;
  cache_read?: number;
  cache_write?: number;
  output?: number;
  reasoning?: number;
}

export interface MessageMeta {
  /** ISO-8601 UTC commit time recorded by the SDK (history path). */
  created_at?: string;
  model?: string;
  provider?: string;
  stop_reason?: string;
  /** The run error message, set with `stop_reason: "error"`. */
  error?: string;
  /** Compact markers only: what started the compaction. */
  trigger?: "auto" | "manual";
  context_window?: number;
  /** User messages delivered inside a run: set on merged steers. */
  steer?: boolean;
  /** User messages delivered inside a run: the merged items' input ids. */
  input_ids?: string[];
  /** Pending messages from a session snapshot: the item's client id. */
  input_id?: string;
  /** Per-request token counts persisted by the SDK (history path). */
  usage?: Record<string, number>;
  /** Per-request cost persisted by the SDK (history path). */
  cost?: Cost;
  /** Streaming path: turn-cumulative values patched from SSE usage events. */
  context_tokens?: number | null;
  turn_usage?: Record<string, number>;
  turn_cost?: Cost | null;
  turn_duration_ms?: number | null;
  [key: string]: unknown;
}

/** Token counts and USD cost summed over one or more requests. */
export interface UsageTotals {
  total_tokens?: number;
  input_tokens?: number;
  output_tokens?: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  reasoning_tokens?: number;
  cost?: Cost;
}

/** Per-turn usage stats derived by buildRenderMessages() for one assistant bubble. */
export interface TurnStats extends UsageTotals {
  context_tokens?: number;
  context_window?: number;
  /** Opening user message to the latest record reported by a usage event. */
  duration_ms?: number;
}

/** How a turn ended before its final response: a user stop or an error. */
export type Interruption = "cancelled" | "error";

export interface ChatMessage {
  role: "user" | "assistant" | "compact";
  content: MessageBlock[];
  meta?: MessageMeta;
  /** Derived per-turn stats; only set on render assistant messages. */
  stats?: TurnStats;
  /** Derived; set on a render assistant whose turn ended early. */
  interruption?: Interruption;
  renderKey?: string;
  sourceIndex?: number;
}

export interface CompactMarkerMessage {
  kind: "compact-marker";
  sourceIndex: number;
  renderKey: string;
}

export type AgentStatus = "completed" | "failed" | "cancelled";

/** How a subagent call or turn ended, summed over the records it added. */
export interface AgentOutcome {
  status: AgentStatus;
  tool_calls: number;
  duration_ms: number;
  cost?: Cost;
}

/** A finished background job, read from a `meta.job` text block. */
export type JobResult =
  | {
      name: "bash";
      id: string;
      tool_use_id: string;
      /** The shortened command. */
      label: string;
      /** The full command from the call that started the job, else the label. */
      command: string;
      exit_code: number;
      /** The bounded output tail, without the notification's header lines. */
      output: string;
    }
  | (AgentOutcome & {
      name: "agent";
      id: string;
      tool_use_id: string;
      /** The agent's description. */
      label: string;
      /** The child session. */
      session_id: string;
      /** The agent's final reply, without the notification's header line. */
      output: string;
    });

/** The background results that opened a turn, in the user bubble's place. */
export interface JobMarkerMessage {
  kind: "job-marker";
  jobs: JobResult[];
  sourceIndex: number;
  renderKey: string;
}

export type RenderMessage = ChatMessage | CompactMarkerMessage | JobMarkerMessage;

export function isChatMessage(message: RenderMessage): message is ChatMessage {
  return "role" in message;
}

export function isCompactMarker(message: RenderMessage): message is CompactMarkerMessage {
  return "kind" in message && message.kind === "compact-marker";
}

/** A tool call waiting for approval, from a `permission_request` event. */
export interface PermissionRequest {
  request_id: string;
  tool_use_id: string;
  tool_name: string;
  preview: string;
  /** The description of the subagent whose tool call this is. */
  agent?: string;
  /** The description of the `python` call whose code made this call. */
  script?: string;
}

export interface ThemeContextValue {
  theme: Theme;
  resolvedTheme: Exclude<Theme, "system">;
  setTheme: (theme: Theme) => void;
}

/** The subagent transcript the dialog shows: a child of the session it was opened in. */
export interface TranscriptTarget {
  sessionId: string;
  childId: string;
}
