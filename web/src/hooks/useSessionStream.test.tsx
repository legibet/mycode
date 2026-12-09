import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { RunInfo } from "@/api";
import { type StreamEnd, useSessionStream } from "@/hooks/useSessionStream";

const RUN: RunInfo = {
  id: "run-1",
  session_id: "p/c",
  kind: "agent",
  status: "running",
  last_seq: 1,
};

/** A stream response that stays open until `end()` sends `[DONE]`, and
 * fails like a real fetch body when its request is aborted. */
function openStream() {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  const respond = (init?: RequestInit) => {
    init?.signal?.addEventListener("abort", () =>
      controller.error(new DOMException("aborted", "AbortError")),
    );
    return new Response(stream, { status: 200 });
  };
  const end = () => {
    controller.enqueue(new TextEncoder().encode("data: [DONE]\n\n"));
    controller.close();
  };
  return { respond, end };
}

function renderStream() {
  return renderHook(() => useSessionStream({ initialSessionId: "p/c", reload: async () => null }));
}

describe("useSessionStream", () => {
  it("hands the state to a newer stream and resolves the older one with null", async () => {
    const first = openStream();
    const second = openStream();
    globalThis.fetch = vi
      .fn()
      .mockImplementationOnce(async (_url, init?: RequestInit) => first.respond(init))
      .mockImplementationOnce(async (_url, init?: RequestInit) =>
        second.respond(init),
      ) as typeof fetch;
    const { result } = renderStream();

    let older!: Promise<StreamEnd | null>;
    let newer!: Promise<StreamEnd | null>;
    act(() => {
      older = result.current.follow(RUN, "p/c");
    });
    await waitFor(() => expect(result.current.isStreaming()).toBe(true));
    act(() => {
      newer = result.current.follow({ ...RUN, id: "run-2" }, "p/c");
    });
    expect(result.current.activeRunRef.current?.id).toBe("run-2");

    await expect(older).resolves.toBeNull();
    second.end();
    await expect(newer).resolves.toMatchObject({ sawDone: true });
  });

  it("aborts the followed stream when it unmounts", async () => {
    const { respond } = openStream();
    let signal: AbortSignal | undefined;
    globalThis.fetch = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      signal = init?.signal ?? undefined;
      return respond(init);
    }) as typeof fetch;
    const { result, unmount } = renderStream();

    let end!: Promise<StreamEnd | null>;
    act(() => {
      end = result.current.follow(RUN, "p/c");
    });
    await waitFor(() => expect(signal).toBeDefined());
    unmount();

    expect(signal?.aborted).toBe(true);
    await expect(end).resolves.toBeNull();
  });
});
