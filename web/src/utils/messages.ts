/** Message block helpers and the render-message projection. */

import type {
  AgentOutcome,
  AttachedFile,
  ChatMessage,
  CompactMarkerMessage,
  Cost,
  DocumentBlock,
  Interruption,
  JobResult,
  MessageBlock,
  MessageMeta,
  RenderMessage,
  TextBlock,
  ThinkingBlock,
  ToolInput,
  ToolResultBlock,
  ToolRuntime,
  ToolUseBlock,
  TurnStats,
  UsageTotals,
  WorkspaceFileReference,
} from "@/types";
import { isChatMessage, isCompactMarker } from "@/types";

interface ToolCall {
  id: string;
  name: string;
  input: ToolInput;
}

interface ToolIndexEntry {
  messageIndex: number;
  blockIndex: number;
}

// Shared frozen ref so memo equality holds across tool_use blocks.
const EMPTY_TOOL_INPUT: ToolInput = Object.freeze({}) as ToolInput;

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function getBlocks(message?: ChatMessage | null): MessageBlock[] {
  return Array.isArray(message?.content) ? message.content : [];
}

function cloneBlock(block: MessageBlock, renderKey: string | null = null): MessageBlock {
  const next = { ...block };
  if (next.meta) next.meta = { ...next.meta };
  if (renderKey) next.renderKey = renderKey;
  return next;
}

function createMessage(role: ChatMessage["role"], content: MessageBlock[] = []): ChatMessage {
  return { role, content };
}

function createTextBlock(text: string): TextBlock {
  return { type: "text", text };
}

function escapeHtmlAttribute(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll('"', "&quot;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function createAttachedTextBlock(text: string, name: string): TextBlock {
  return {
    type: "text",
    text: `<file name="${escapeHtmlAttribute(name)}">\n${text}\n</file>`,
    meta: { attachment: true, path: name },
  };
}

function createThinkingBlock(text: string): ThinkingBlock {
  return { type: "thinking", text };
}

function createToolResultBlock(
  toolUseId: string,
  output: string | null,
  metadata: Record<string, unknown> | null,
  isError = false,
): ToolResultBlock {
  return {
    type: "tool_result",
    tool_use_id: toolUseId,
    output,
    metadata,
    is_error: isError,
  };
}

function createImageBlock(data: string, mimeType: string, name?: string): MessageBlock {
  const block: MessageBlock = { type: "image", data, mime_type: mimeType };
  if (name) block.name = name;
  return block;
}

function createDocumentBlock(data: string, mimeType: string, name?: string): DocumentBlock {
  const block: DocumentBlock = { type: "document", data, mime_type: mimeType };
  if (name) block.name = name;
  return block;
}

function createAttachmentBlock(attachment: AttachedFile): MessageBlock {
  if (attachment.kind === "image") {
    return createImageBlock(attachment.data, attachment.mime_type, attachment.name);
  }
  if (attachment.kind === "document") {
    return createDocumentBlock(attachment.data, attachment.mime_type, attachment.name);
  }
  return createAttachedTextBlock(attachment.text, attachment.name);
}

/**
 * Optimistic block for an inline @ workspace reference. Only the server has
 * the bytes, so text renders as an empty `<file>` snapshot and image/PDF as
 * empty-data blocks that the bubble shows as file cards; a session reload
 * replaces them with the server-persisted real blocks.
 */
function createWorkspaceRefBlock(ref: WorkspaceFileReference): MessageBlock {
  if (ref.kind === "image") {
    return createImageBlock("", "", ref.name);
  }
  if (ref.kind === "document") {
    return createDocumentBlock("", "application/pdf", ref.name);
  }
  return createAttachedTextBlock("", ref.path);
}

export function createUserMessage(
  text: string,
  attachments: AttachedFile[],
  workspaceFiles: WorkspaceFileReference[],
): ChatMessage {
  const blocks: MessageBlock[] = [];
  if (text) blocks.push(createTextBlock(text));
  for (const ref of workspaceFiles) {
    blocks.push(createWorkspaceRefBlock(ref));
  }
  for (const attachment of attachments) {
    blocks.push(createAttachmentBlock(attachment));
  }
  return createMessage("user", blocks);
}

export function createAssistantMessage(content: MessageBlock[] = []): ChatMessage {
  return createMessage("assistant", content);
}

function ensureTailAssistant(messages: ChatMessage[]): {
  messages: ChatMessage[];
  index: number;
} {
  const next = [...messages];
  const lastIndex = next.length - 1;
  if (lastIndex >= 0 && next[lastIndex]?.role === "assistant") {
    return { messages: next, index: lastIndex };
  }
  next.push(createAssistantMessage([]));
  return { messages: next, index: next.length - 1 };
}

export function appendAssistantDelta(
  messages: ChatMessage[],
  blockType: "thinking" | "text",
  delta: string,
): ChatMessage[] {
  const { messages: next, index } = ensureTailAssistant(messages);
  const assistant = next[index] ?? createAssistantMessage([]);
  const content = [...getBlocks(assistant)];
  const lastBlock = content[content.length - 1];

  if (lastBlock?.type === blockType) {
    content[content.length - 1] = {
      ...lastBlock,
      text: `${lastBlock.text || ""}${delta}`,
    };
  } else {
    content.push(blockType === "thinking" ? createThinkingBlock(delta) : createTextBlock(delta));
  }

  next[index] = { ...assistant, content };
  return next;
}

export function appendToolUse(messages: ChatMessage[], toolCall: ToolCall): ChatMessage[] {
  // Tail-aware: a backward scan would attach the new tool to the previous
  // turn's assistant when the tail is a tool-result user message or compact.
  const { messages: next, index } = ensureTailAssistant(messages);
  const assistant = next[index];
  if (!assistant) return next;
  next[index] = {
    ...assistant,
    content: [
      ...getBlocks(assistant),
      { type: "tool_use", id: toolCall.id, name: toolCall.name, input: toolCall.input },
    ],
  };
  return next;
}

function isToolResultOnlyUserMessage(message?: ChatMessage): boolean {
  const blocks = getBlocks(message);
  return (
    message?.role === "user" &&
    blocks.length > 0 &&
    blocks.every((block) => block?.type === "tool_result")
  );
}

export function appendToolResult(
  messages: ChatMessage[],
  toolUseId: string,
  output: string | null,
  metadata: Record<string, unknown> | null,
  isError = false,
): ChatMessage[] {
  const block = createToolResultBlock(toolUseId, output, metadata, isError);
  const next = [...messages];
  const lastIndex = next.length - 1;

  if (lastIndex >= 0 && isToolResultOnlyUserMessage(next[lastIndex])) {
    const lastMessage = next[lastIndex];
    if (!lastMessage) return next;
    next[lastIndex] = {
      ...lastMessage,
      content: [...getBlocks(lastMessage), block],
    };
    return next;
  }

  next.push(createMessage("user", [block]));
  return next;
}

export function updateLatestThinkingDuration(
  messages: ChatMessage[],
  durationMs: number,
): ChatMessage[] {
  for (let messageIndex = messages.length - 1; messageIndex >= 0; messageIndex--) {
    const message = messages[messageIndex];
    if (message?.role !== "assistant") continue;

    const content = getBlocks(message);
    for (let blockIndex = content.length - 1; blockIndex >= 0; blockIndex--) {
      const block = content[blockIndex];
      if (block?.type !== "thinking") continue;

      const next = [...messages];
      const nextContent = [...content];
      nextContent[blockIndex] = {
        ...block,
        meta: {
          ...(isObject(block.meta) ? block.meta : {}),
          duration_ms: durationMs,
        },
      };
      next[messageIndex] = { ...message, content: nextContent };
      return next;
    }
  }

  return messages;
}

/**
 * Mark the tail assistant as stopped, as the SDK marks the partial response
 * it persists. A cancel between responses leaves no assistant at the tail;
 * an error always gets one so its message has a bubble to render in.
 */
export function markTailAssistantStopped(
  messages: ChatMessage[],
  stopReason: "error" | "cancelled",
  error?: string,
): ChatMessage[] {
  if (stopReason === "cancelled" && messages.at(-1)?.role !== "assistant") {
    return messages;
  }
  const { messages: next, index } = ensureTailAssistant(messages);
  const tail = next[index] ?? createAssistantMessage([]);
  const meta: MessageMeta = { ...tail.meta, stop_reason: stopReason };
  if (error !== undefined) meta.error = error;
  next[index] = { ...tail, meta };
  return next;
}

/**
 * Split an assistant turn's blocks into its work, its answer (the trailing
 * text), and an automatic compaction after the answer, which folds with the
 * work.
 */
export function splitTurn(blocks: MessageBlock[]): {
  work: MessageBlock[];
  answer: MessageBlock[];
  afterAnswer: MessageBlock[];
} {
  let answerEnd = blocks.length;
  while (blocks[answerEnd - 1]?.type === "compact") answerEnd--;
  let answerStart = answerEnd;
  while (blocks[answerStart - 1]?.type === "text") answerStart--;
  return {
    work: blocks.slice(0, answerStart),
    answer: blocks.slice(answerStart, answerEnd),
    afterAnswer: blocks.slice(answerEnd),
  };
}

export function updateLatestAssistantMeta(
  messages: ChatMessage[],
  patch: Partial<MessageMeta>,
): ChatMessage[] {
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];
    if (message?.role !== "assistant") continue;
    const next = [...messages];
    next[i] = { ...message, meta: { ...message.meta, ...patch } };
    return next;
  }
  return messages;
}

function buildToolRuntime(
  runtime: ToolRuntime | undefined,
  toolResultBlock: ToolResultBlock | null,
): ToolRuntime {
  const output = typeof runtime?.output === "string" ? runtime.output : "";
  const runtimeFinal = typeof runtime?.finalOutput === "string" ? runtime.finalOutput : null;
  const persistedOutput =
    typeof toolResultBlock?.output === "string" ? toolResultBlock.output : null;
  const finalOutput = runtimeFinal ?? persistedOutput;
  const runtimeMetadata = isObject(runtime?.metadata) ? runtime.metadata : null;
  const persistedMetadata = isObject(toolResultBlock?.metadata) ? toolResultBlock.metadata : null;
  const metadata = runtimeMetadata ?? persistedMetadata;
  const isError = Boolean(
    runtime?.isError ||
    toolResultBlock?.is_error ||
    (typeof finalOutput === "string" && finalOutput.startsWith("error:")),
  );

  return {
    pending: Boolean(runtime?.pending),
    output,
    finalOutput,
    metadata,
    isError,
  };
}

/**
 * A `python` call with the calls its code made as child tool rows: the calls
 * this view saw start, with their live runtimes, else those its result
 * metadata lists, which is all a reloaded session has.
 */
function withChildren(
  block: ToolUseBlock,
  toolRuntimeById: Record<string, ToolRuntime>,
): ToolUseBlock {
  if (block.name !== "python") return block;
  const live = toolRuntimeById[block.id]?.calls;
  if (live?.length) {
    return {
      ...block,
      children: live.map((call) => ({
        type: "tool_use",
        id: call.id,
        name: call.name,
        input: isObject(call.input) ? call.input : EMPTY_TOOL_INPUT,
        runtime: buildToolRuntime(toolRuntimeById[call.id], null),
        renderKey: call.id,
      })),
    };
  }
  const metadata = block.runtime?.metadata;
  const calls = metadata?.["calls"];
  if (!Array.isArray(calls)) return block;
  const omitted = metadata?.["omitted"];
  return {
    ...block,
    children: calls.filter(isObject).map((call, index) => {
      // The SDK numbers nested calls under their parent in the order they
      // were made, the order of the records, so a reload keeps the live keys.
      const id = `${block.id}/${index + 1}`;
      const output = call["output"];
      const result = createToolResultBlock(
        id,
        typeof output === "string" ? output : null,
        isObject(call["metadata"]) ? call["metadata"] : null,
        call["is_error"] === true,
      );
      return {
        type: "tool_use",
        id,
        name: typeof call["name"] === "string" ? call["name"] : "tool",
        input: isObject(call["input"]) ? call["input"] : EMPTY_TOOL_INPUT,
        runtime: buildToolRuntime(undefined, result),
        renderKey: id,
      };
    }),
    omittedChildren: typeof omitted === "number" ? omitted : 0,
  };
}

function createCompactMarker(sourceIndex: number): CompactMarkerMessage {
  return {
    kind: "compact-marker",
    sourceIndex,
    renderKey: `compact:${sourceIndex}`,
  };
}

const USAGE_TOKEN_KEYS = [
  "total_tokens",
  "input_tokens",
  "output_tokens",
  "cache_read_tokens",
  "cache_write_tokens",
  "reasoning_tokens",
] as const;

function readCost(value: unknown): Cost | undefined {
  return isObject(value) && typeof value["total"] === "number"
    ? (value as unknown as Cost)
    : undefined;
}

/** Session totals from the server's `session_usage` / `session_cost` pair. */
export function readUsageTotals(
  usage: Record<string, number> | null | undefined,
  cost: Cost | null | undefined,
): UsageTotals | null {
  const totals: UsageTotals = {};
  for (const key of USAGE_TOKEN_KEYS) {
    const value = usage?.[key];
    if (value !== undefined) totals[key] = value;
  }
  if (cost) totals.cost = cost;
  return Object.keys(totals).length > 0 ? totals : null;
}

/**
 * Session or turn totals plus a blocking subagent call's spend, from its
 * result metadata's `usage` and `cost`; the totals unchanged when it carries
 * neither.
 */
export function addAgentSpend<T extends UsageTotals>(
  totals: T | null,
  metadata: Record<string, unknown>,
): T | null {
  const usage = isObject(metadata["usage"]) ? metadata["usage"] : {};
  const cost = readCost(metadata["cost"]);
  const next = { ...totals } as T;
  let added = false;
  for (const key of USAGE_TOKEN_KEYS) {
    const value = usage[key];
    if (typeof value !== "number") continue;
    next[key] = (next[key] ?? 0) + value;
    added = true;
  }
  if (cost) {
    const total = addCost(next.cost, cost);
    if (total) next.cost = total;
    added = true;
  }
  return added ? next : totals;
}

function addCost(total: Cost | undefined, request: Cost | undefined) {
  if (!request) return total;
  if (!total) return { ...request };

  const totalValue = total.total + request.total;
  if (
    total.input === undefined ||
    total.output === undefined ||
    request.input === undefined ||
    request.output === undefined
  ) {
    return { total: totalValue };
  }

  const result: Cost = {
    input: total.input + request.input,
    output: total.output + request.output,
    total: totalValue,
  };
  if (total.cache_read !== undefined || request.cache_read !== undefined) {
    result.cache_read = (total.cache_read ?? 0) + (request.cache_read ?? 0);
  }
  if (total.cache_write !== undefined || request.cache_write !== undefined) {
    result.cache_write = (total.cache_write ?? 0) + (request.cache_write ?? 0);
  }
  if (total.reasoning !== undefined || request.reasoning !== undefined) {
    result.reasoning = (total.reasoning ?? 0) + (request.reasoning ?? 0);
  }
  return result;
}

const ZONED_TIMESTAMP = /(?:Z|[+-]\d{2}:?\d{2})$/i;

/** Milliseconds between two SDK timestamps; zone-free stamps are unknown, as in the SDK. */
function elapsedMs(start: string | undefined, end: string | undefined): number | undefined {
  if (!start || !end || !ZONED_TIMESTAMP.test(start) || !ZONED_TIMESTAMP.test(end)) {
    return undefined;
  }
  const ms = Date.parse(end) - Date.parse(start);
  return Number.isNaN(ms) ? undefined : Math.max(0, ms);
}

/**
 * Fold one raw record's meta into the turn stats of its render bubble.
 *
 * Two mutually exclusive shapes feed this:
 * - Streaming: SSE usage events patch turn-CUMULATIVE `turn_usage` /
 *   `turn_cost` / `turn_duration_ms` onto each raw message, so the latest
 *   raw carrying them replaces everything accumulated before — summing would
 *   double-count.
 * - History: each raw carries its persisted per-request `usage` and `cost`,
 *   which sum across the turn. Duration comes from the records' timestamps
 *   in buildRenderMessages().
 *
 * Usage and cost are independent. A new usage record without a context total
 * clears the previous occupancy; a raw with neither usage nor cost contributes
 * nothing.
 */
function foldTurnStats(
  prev: TurnStats | undefined,
  meta: MessageMeta | undefined,
): TurnStats | undefined {
  if (!meta) return prev;
  const contextWindow =
    typeof meta.context_window === "number" ? meta.context_window : prev?.context_window;

  if (meta.turn_usage !== undefined || meta.turn_cost !== undefined) {
    const stats: TurnStats = {};
    if (contextWindow !== undefined) stats.context_window = contextWindow;
    if (typeof meta.context_tokens === "number") {
      stats.context_tokens = meta.context_tokens;
    }
    for (const key of USAGE_TOKEN_KEYS) {
      const value = meta.turn_usage?.[key];
      if (value !== undefined) stats[key] = value;
    }
    const cost = readCost(meta.turn_cost);
    if (cost) stats.cost = cost;
    if (typeof meta.turn_duration_ms === "number") {
      stats.duration_ms = meta.turn_duration_ms;
    }
    return stats;
  }

  const usage = isObject(meta.usage) ? meta.usage : null;
  const requestCost = readCost(meta.cost);
  if (!usage && !requestCost) return prev;

  const stats: TurnStats = { ...prev };
  if (contextWindow !== undefined) stats.context_window = contextWindow;
  if (usage) {
    // Context occupancy is the latest request's total, never a sum.
    const totalTokens = usage["total_tokens"];
    delete stats.context_tokens;
    if (typeof totalTokens === "number") {
      stats.context_tokens = totalTokens;
    }
    for (const key of USAGE_TOKEN_KEYS) {
      const value = usage[key];
      if (typeof value === "number") stats[key] = (stats[key] ?? 0) + value;
    }
  }
  const cost = addCost(stats.cost, requestCost);
  if (cost) stats.cost = cost;
  return stats;
}

/**
 * The outcome fields an agent call's result metadata, its job notification,
 * and its `agent.json` share; null when `status` is not one.
 */
export function readAgentOutcome(value: unknown): AgentOutcome | null {
  if (!isObject(value)) return null;
  const status = value["status"];
  if (status !== "completed" && status !== "failed" && status !== "cancelled") return null;
  const outcome: AgentOutcome = {
    status,
    tool_calls: typeof value["tool_calls"] === "number" ? value["tool_calls"] : 0,
    duration_ms: typeof value["duration_ms"] === "number" ? value["duration_ms"] : 0,
  };
  const cost = readCost(value["cost"]);
  if (cost) outcome.cost = cost;
  return outcome;
}

/** A background job notification: a text block whose `meta.job` names the job (`docs/sessions.md`). */
export function isJobBlock(
  block: MessageBlock,
): block is TextBlock & { meta: Record<string, unknown> } {
  return block.type === "text" && Boolean(block.meta?.["job"]);
}

/**
 * Read a background job notification. A bash job's full command comes from
 * the input of the call that started it, `startInput`, when it is projected.
 */
function jobResult(
  block: TextBlock,
  startInput: (toolUseId: string) => Record<string, unknown> | undefined,
): JobResult {
  const job = isObject(block.meta?.["job"]) ? block.meta["job"] : {};
  const id = typeof job["id"] === "string" ? job["id"] : "";
  const toolUseId = typeof job["tool_use_id"] === "string" ? job["tool_use_id"] : "";
  const label = typeof job["label"] === "string" ? job["label"] : "";
  // The text is the header lines, a blank line, then the output.
  const output = block.text.split("\n\n").slice(1).join("\n\n");
  if (job["name"] === "agent") {
    return {
      name: "agent",
      id,
      tool_use_id: toolUseId,
      label,
      session_id: typeof job["session_id"] === "string" ? job["session_id"] : "",
      output,
      ...(readAgentOutcome(job) ?? { status: "failed", tool_calls: 0, duration_ms: 0 }),
    };
  }
  const command = startInput(toolUseId)?.["command"];
  return {
    name: "bash",
    id,
    tool_use_id: toolUseId,
    label,
    command: typeof command === "string" && command ? command : label,
    exit_code: typeof job["exit_code"] === "number" ? job["exit_code"] : 0,
    output,
  };
}

/** What a finished job adds to the metadata of the call that started it: how it ended, and its output. */
function jobFields(job: JobResult): Record<string, unknown> {
  if (job.name === "bash") return { exit_code: job.exit_code, job_output: job.output };
  const { status, tool_calls, duration_ms, cost } = job;
  return { status, tool_calls, duration_ms, ...(cost && { cost }), job_output: job.output };
}

/** A running job's fields, and the key of its start card's metadata. */
const RUNNING = { running: true };

// The start card's metadata with its job's fields, built once per metadata
// object and job state: MessageBubble compares metadata by identity. A
// finished job's state is keyed by its notification block, which keeps its
// identity across projections.
const metadataWithJob = new WeakMap<object, WeakMap<object, Record<string, unknown>>>();

/** Mark the call that started a background job with the job's state. */
function withJobFields(
  block: ToolUseBlock,
  key: object,
  fields: Record<string, unknown>,
): ToolUseBlock {
  const runtime = block.runtime;
  if (!runtime?.metadata) return block;
  let variants = metadataWithJob.get(runtime.metadata);
  if (!variants) {
    variants = new WeakMap();
    metadataWithJob.set(runtime.metadata, variants);
  }
  let metadata = variants.get(key);
  if (!metadata) {
    metadata = { ...runtime.metadata, ...fields };
    variants.set(key, metadata);
  }
  return { ...block, runtime: { ...runtime, metadata } };
}

function createRenderAssistantMessage(sourceIndex: number): ChatMessage {
  return {
    role: "assistant",
    content: [],
    renderKey: `assistant:${sourceIndex}`,
    sourceIndex,
  };
}

/** Join consecutive thinking blocks as they stream: one text, with the duration the last one holds. */
function joinThinking(blocks: MessageBlock[]): MessageBlock[] {
  const joined: MessageBlock[] = [];
  for (const block of blocks) {
    const previous = joined.at(-1);
    if (block.type === "thinking" && previous?.type === "thinking") {
      joined[joined.length - 1] = { ...block, text: previous.text + block.text };
    } else {
      joined.push(block);
    }
  }
  return joined;
}

/**
 * Project rawMessages + toolRuntimeById into the shape the UI consumes.
 */
export function buildRenderMessages(
  messages: ChatMessage[],
  toolRuntimeById: Record<string, ToolRuntime> = {},
  /** The `tool_use` ids of background jobs still running in the session. */
  runningJobs: ReadonlySet<string> = new Set(),
): RenderMessage[] {
  if (!Array.isArray(messages)) return [];

  const result: RenderMessage[] = [];
  const toolIndex = new Map<string, ToolIndexEntry>();
  // Finished background jobs and their notifications, by the tool_use that started them.
  const finishedJobs = new Map<string, { job: JobResult; notice: TextBlock }>();
  let currentAssistant: ChatMessage | null = null;
  // A turn runs from a real user message to the next one and renders as one
  // assistant bubble, which owns the turn's stats.
  let turnStats: TurnStats | undefined;
  let turnOwnerIndex: number | null = null;
  let turnStartedAt: string | undefined;
  // Latest persisted record that the SDK reported a usage event for.
  let turnEndedAt: string | undefined;
  let turnInterruption: Interruption | undefined;
  // Results of the turn's blocking agent calls: their spend is billed to the
  // child session, not to the parent's records or usage events.
  let turnAgentResults: Record<string, unknown>[] = [];

  const commitTurn = () => {
    for (const metadata of turnAgentResults) {
      turnStats = addAgentSpend(turnStats ?? null, metadata) ?? undefined;
    }
    // A streamed duration wins: a reattached run's history ends before the
    // records still streaming.
    const durationMs = turnStats?.duration_ms ?? elapsedMs(turnStartedAt, turnEndedAt);
    if (durationMs !== undefined) {
      turnStats = { ...turnStats, duration_ms: durationMs };
    }
    if ((turnStats || turnInterruption) && turnOwnerIndex !== null) {
      const owner = result[turnOwnerIndex];
      if (owner && isChatMessage(owner)) {
        const next: ChatMessage = { ...owner };
        if (turnStats) next.stats = turnStats;
        if (turnInterruption) next.interruption = turnInterruption;
        result[turnOwnerIndex] = next;
      }
    }
    turnStats = undefined;
    turnOwnerIndex = null;
    turnStartedAt = undefined;
    turnEndedAt = undefined;
    turnInterruption = undefined;
    turnAgentResults = [];
  };

  const projectedInput = (toolUseId: string) => findToolUse(result, toolUseId)?.input;

  const ensureAssistantRenderMessage = (sourceIndex: number) => {
    if (currentAssistant) return currentAssistant;
    currentAssistant = createRenderAssistantMessage(sourceIndex);
    result.push(currentAssistant);
    return currentAssistant;
  };

  for (const [sourceIndex, message] of messages.entries()) {
    const role = message?.role;
    const blocks = getBlocks(message);

    if (role === "compact") {
      const meta = message?.meta as MessageMeta | undefined;
      if (meta?.trigger !== "auto") {
        // Manual and untagged markers stand alone between turns.
        commitTurn();
        result.push(createCompactMarker(sourceIndex));
        currentAssistant = null;
        continue;
      }
      // The summary request is billed to the turn, but the context occupancy
      // after compaction is unknown until the next request reports it.
      turnStats = foldTurnStats(turnStats, meta);
      if (turnStats) delete turnStats.context_tokens;
      if (meta.created_at) turnEndedAt = meta.created_at;
      // Compaction runs ahead of a request, so a turn that ends on the marker
      // was stopped, or failed without a persisted record, before the response.
      turnInterruption = "cancelled";
      const assistantMessage = ensureAssistantRenderMessage(sourceIndex);
      currentAssistant = {
        ...assistantMessage,
        content: [
          ...getBlocks(assistantMessage),
          { type: "compact", renderKey: `compact:${sourceIndex}` },
        ],
      };
      turnOwnerIndex = result.length - 1;
      result[turnOwnerIndex] = currentAssistant;
      continue;
    }

    if (role === "user") {
      const userBlocks: MessageBlock[] = [];
      const toolResults: ToolResultBlock[] = [];
      const jobs: JobResult[] = [];

      for (const [blockIndex, block] of blocks.entries()) {
        if (block?.type === "text" && block.meta?.["skill_snapshot"]) {
          continue;
        }
        if (isJobBlock(block)) {
          const job = jobResult(block, projectedInput);
          jobs.push(job);
          finishedJobs.set(job.tool_use_id, { job, notice: block });
          continue;
        }
        if (
          (block?.type === "text" && block.text) ||
          block?.type === "image" ||
          block?.type === "document"
        ) {
          userBlocks.push(cloneBlock(block, `user:${sourceIndex}:${blockIndex}`));
        } else if (block?.type === "tool_result") {
          toolResults.push(block);
        }
      }

      if (userBlocks.length > 0 || jobs.length > 0) {
        const userMeta = message?.meta as MessageMeta | undefined;
        if (userMeta?.steer) {
          // Tool results followed by a steer mean the turn continued with it,
          // not that it stopped between rounds. The segment the steer closes
          // runs to the steer message, as the SDK's closing usage event does.
          if (turnInterruption === "cancelled") turnInterruption = undefined;
          if (userMeta.created_at) turnEndedAt = userMeta.created_at;
        }
        commitTurn();
        turnStartedAt = userMeta?.created_at;
        currentAssistant = null;
        if (jobs.length > 0) {
          // Background results open the turn as the event that caused it:
          // alone for a wake, or ahead of the user's bubble when they rode
          // along with it. They are not the reply's work, so it never folds
          // over them.
          result.push({
            kind: "job-marker",
            jobs,
            sourceIndex,
            renderKey: `jobs:${sourceIndex}`,
          });
        }
        if (userBlocks.length > 0) {
          const userMsg: ChatMessage = {
            role: "user",
            content: userBlocks,
            renderKey: `user:${sourceIndex}`,
            sourceIndex,
          };
          if (isObject(message?.meta)) userMsg.meta = { ...(message.meta as MessageMeta) };
          result.push(userMsg);
          currentAssistant = null;
        }
      }

      if (toolResults.length === 0) continue;

      // A turn that ends on tool results never got its next response: it was
      // stopped between rounds, or failed without a persisted record.
      turnInterruption = "cancelled";
      const assistantMessage = ensureAssistantRenderMessage(sourceIndex);
      let assistantContent = [...getBlocks(assistantMessage)];

      for (const block of toolResults) {
        const toolUseId = block.tool_use_id;
        const runtime = toolUseId ? toolRuntimeById[toolUseId] : undefined;
        const entry = toolUseId ? toolIndex.get(toolUseId) : undefined;

        if (entry) {
          // Tool result for a tool_use we already projected — splice the
          // runtime/result back onto that tool_use block.
          const target = result[entry.messageIndex];
          if (target && isChatMessage(target)) {
            const targetContent = [...getBlocks(target)];
            const targetBlock = targetContent[entry.blockIndex];
            if (targetBlock?.type === "tool_use") {
              if (targetBlock.name === "agent" && isObject(block.metadata)) {
                turnAgentResults.push(block.metadata);
              }
              targetContent[entry.blockIndex] = withChildren(
                { ...targetBlock, runtime: buildToolRuntime(runtime, block) },
                toolRuntimeById,
              );
              const updatedMessage = { ...target, content: targetContent };
              result[entry.messageIndex] = updatedMessage;
              if (entry.messageIndex === result.length - 1) {
                currentAssistant = updatedMessage;
                assistantContent = targetContent;
              }
            }
          }
          continue;
        }

        // Orphan tool_result (no matching tool_use seen) — surface it as a
        // synthetic tool_use block on the current assistant so the UI still
        // shows it instead of silently dropping.
        const nextBlock: ToolUseBlock = {
          type: "tool_use",
          id: toolUseId || "",
          name: "tool",
          input: EMPTY_TOOL_INPUT,
          runtime: buildToolRuntime(runtime, block),
        };
        const blockIndex = assistantContent.length;
        nextBlock.renderKey = toolUseId || `tool-result:${sourceIndex}:${blockIndex}`;
        assistantContent.push(nextBlock);
        currentAssistant = { ...assistantMessage, content: assistantContent };
        result[result.length - 1] = currentAssistant;
        if (toolUseId) {
          toolIndex.set(toolUseId, {
            messageIndex: result.length - 1,
            blockIndex,
          });
        }
      }

      continue;
    }

    if (role !== "assistant") continue;

    const assistantMessage = ensureAssistantRenderMessage(sourceIndex);
    const assistantContent = [...getBlocks(assistantMessage)];
    const messageIndex = result.length - 1;

    const streamedBlocks = joinThinking(blocks);
    for (const [sourceBlockIndex, block] of streamedBlocks.entries()) {
      if (block?.type === "thinking") {
        // Thinking may have no text, or none yet: it shows once it has a
        // duration, or while it is under way at the end of a streaming response.
        const underWay =
          sourceIndex === messages.length - 1 &&
          sourceBlockIndex === streamedBlocks.length - 1 &&
          !message.meta?.stop_reason;
        if (block.text || block.meta?.["duration_ms"] != null || underWay) {
          assistantContent.push(cloneBlock(block, `assistant:${sourceIndex}:${sourceBlockIndex}`));
        }
        continue;
      }

      if (block?.type === "text" && block.text) {
        assistantContent.push(cloneBlock(block, `assistant:${sourceIndex}:${sourceBlockIndex}`));
        continue;
      }

      if (block?.type !== "tool_use") continue;

      const renderBlock: ToolUseBlock = {
        type: "tool_use",
        id: block.id,
        name: block.name,
        input: isObject(block.input) ? block.input : EMPTY_TOOL_INPUT,
        runtime: buildToolRuntime(block.id ? toolRuntimeById[block.id] : undefined, null),
      };
      renderBlock.renderKey = block.id || `assistant:${sourceIndex}:${sourceBlockIndex}`;
      if (isObject(block.meta)) {
        renderBlock.meta = { ...block.meta };
      }
      const blockIndex = assistantContent.length;
      assistantContent.push(withChildren(renderBlock, toolRuntimeById));

      if (block.id) {
        toolIndex.set(block.id, { messageIndex, blockIndex });
      }
    }

    // Tool loops collapse multiple raw assistants into one render message;
    // overwrite (or clear) meta from the latest raw call so the bubble never
    // shows stale per-turn fields from earlier iterations. Turn stats fold
    // across all of the turn's raw messages instead.
    const merged: ChatMessage = {
      ...assistantMessage,
      content: assistantContent,
    };
    const rawMeta = message?.meta as MessageMeta | undefined;
    if (rawMeta) {
      merged.meta = { ...rawMeta };
    } else {
      delete merged.meta;
    }
    turnStats = foldTurnStats(turnStats, rawMeta);
    const stopReason = rawMeta?.stop_reason;
    turnInterruption =
      stopReason === "cancelled" || stopReason === "error" ? stopReason : undefined;
    // A partial response persisted on error or cancel had no usage event.
    if (rawMeta?.created_at && !turnInterruption) {
      turnEndedAt = rawMeta.created_at;
    }
    turnOwnerIndex = messageIndex;
    currentAssistant = merged;
    result[messageIndex] = merged;
  }

  // Mark the call that started a job with the job's state. A call made by a
  // `python` call's code is one of that call's children.
  const markJob = (block: ToolUseBlock): ToolUseBlock => {
    const finished = finishedJobs.get(block.id);
    if (finished) return withJobFields(block, finished.notice, jobFields(finished.job));
    if (runningJobs.has(block.id)) return withJobFields(block, RUNNING, RUNNING);
    const current = block.children;
    if (!current) return block;
    const children = current.map(markJob);
    return children.some((child, index) => child !== current[index])
      ? { ...block, children }
      : block;
  };

  commitTurn();
  return result
    .filter((message, index) => {
      if (!isChatMessage(message)) return true;
      // A response that stopped or failed with no output still says so.
      return (
        (Array.isArray(message.content) && message.content.length > 0) ||
        Boolean(message.interruption) ||
        (index === result.length - 1 && message.role === "assistant")
      );
    })
    .map((message) => {
      if (!isChatMessage(message)) return message;
      if (finishedJobs.size === 0 && runningJobs.size === 0) return message;
      const content = message.content.map((block) =>
        block.type === "tool_use" ? markJob(block) : block,
      );
      return content.some((block, index) => block !== message.content[index])
        ? { ...message, content }
        : message;
    });
}

/**
 * The `tool_use` block with this id in rendered messages, with its runtime,
 * a call made by a `python` call's code included.
 */
export function findToolUse(messages: RenderMessage[], id: string): ToolUseBlock | null {
  for (const message of messages) {
    if (!isChatMessage(message)) continue;
    for (const block of message.content) {
      if (block.type !== "tool_use") continue;
      if (block.id === id) return block;
      const child = block.children?.find((call) => call.id === id);
      if (child) return child;
    }
  }
  return null;
}

/**
 * Current context occupancy from the latest turn with usage. A compact marker
 * stops the scan because pre-compact occupancy is no longer current.
 */
export function currentContext(
  messages: RenderMessage[],
): { tokens: number; window: number } | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];
    if (!message || isCompactMarker(message)) break;
    if (!isChatMessage(message)) continue;
    const stats = message.role === "assistant" ? message.stats : undefined;
    if (!stats) continue;
    if (stats.context_tokens !== undefined && stats.context_window !== undefined) {
      return { tokens: stats.context_tokens, window: stats.context_window };
    }
    break;
  }
  return null;
}
