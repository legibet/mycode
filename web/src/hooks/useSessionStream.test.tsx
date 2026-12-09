import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { RunInfo } from "@/api";
import { useSessionStream } from "@/hooks/useSessionStream";

const RUN: RunInfo = {
  id: "run-1",
  session_id: "p/c",
  kind: "agent",
  status: "running",
  last_seq: 1,
};

/** A stream response that stays open until `end()` sends `[DONE]`. */
function openStream({ abortStream = true } = {}) {
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  let signal: AbortSignal | undefined;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  const respond = (init?: RequestInit) => {
    signal = init?.signal ?? undefined;
    if (abortStream) {
      signal?.addEventListener("abort", () =>
        controller.error(new DOMException("aborted", "AbortError")),
      );
    }
    return new Response(stream, { status: 200 });
  };
  const emit = (event: unknown) => {
    controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`));
  };
  const end = () => {
    controller.enqueue(encoder.encode("data: [DONE]\n\n"));
    controller.close();
  };
  return { respond, emit, end, getSignal: () => signal };
}

function renderStream() {
  return renderHook(() => useSessionStream({ initialSessionId: "p/c", reload: async () => null }));
}

describe("useSessionStream", () => {
  it("hands the state to a newer stream and ignores events from the superseded one", async () => {
    const first = openStream({ abortStream: false });
    const second = openStream();
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockImplementationOnce(async (_url, init?: RequestInit) => first.respond(init))
        .mockImplementationOnce(async (_url, init?: RequestInit) => second.respond(init)),
    );
    const { result } = renderStream();

    let older!: ReturnType<typeof result.current.follow>;
    let newer!: ReturnType<typeof result.current.follow>;
    act(() => {
      older = result.current.follow(RUN, "p/c");
    });
    await waitFor(() => expect(result.current.isStreaming()).toBe(true));

    act(() => {
      newer = result.current.follow({ ...RUN, id: "run-2" }, "p/c");
    });
    expect(first.getSignal()?.aborted).toBe(true);

    // A chunk that arrives on the superseded stream before it closes is ignored,
    // and the stream ending leaves the newer stream active.
    first.emit({ type: "text", delta: "stale", seq: 1 });
    first.end();
    await expect(older).resolves.toBeNull();
    expect(result.current.isStreaming()).toBe(true);
    expect(result.current.messages).toEqual([]);

    await act(async () => {
      second.emit({ type: "text", delta: "fresh", seq: 1 });
      second.end();
      await expect(newer).resolves.toMatchObject({ sawDone: true });
    });
    expect(result.current.isStreaming()).toBe(false);
    expect(result.current.messages).toMatchObject([
      { role: "assistant", content: [{ type: "text", text: "fresh" }] },
    ]);
  });

  it("aborts the followed stream when it unmounts", async () => {
    const live = openStream();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => live.respond(init)),
    );
    const { result, unmount } = renderStream();

    let end!: ReturnType<typeof result.current.follow>;
    act(() => {
      end = result.current.follow(RUN, "p/c");
    });
    await waitFor(() => expect(live.getSignal()).toBeDefined());
    unmount();

    expect(live.getSignal()?.aborted).toBe(true);
    await expect(end).resolves.toBeNull();
  });
});
