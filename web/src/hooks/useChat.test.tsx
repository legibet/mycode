import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useChat } from "@/hooks/useChat";
import type { ChatMessage, RenderMessage } from "@/types";
import { isChatMessage, isCompactMarker } from "@/types";
import { loadActiveSession, saveActiveSession } from "@/utils/storage";

function expectChat(message: RenderMessage | undefined): ChatMessage {
  if (!message || !isChatMessage(message)) {
    throw new Error("expected a ChatMessage, got a marker or undefined");
  }
  return message;
}

function createJsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function sseResponse(body: BodyInit): Response {
  return new Response(body, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

/** An SSE response controlled by the test: `emit` sends events, `end` finishes
 * with `[DONE]`, and `drop` closes early without `[DONE]`. */
function openStream() {
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
  });
  const emit = (...events: unknown[]) => {
    const chunk = events
      .map((event) => `data: ${typeof event === "string" ? event : JSON.stringify(event)}\n\n`)
      .join("");
    controller.enqueue(encoder.encode(chunk));
  };
  const end = (...events: unknown[]) => {
    emit(...events, "[DONE]");
    controller.close();
  };
  const drop = () => {
    controller.close();
  };
  return { response: () => sseResponse(stream), emit, end, drop };
}

/** A `GET /api/sessions/{id}` body; fields a test leaves out take an idle session's values. */
function createSessionResponse(data: Record<string, unknown>): Response {
  return createJsonResponse({
    session_usage: null,
    session_cost: null,
    active_run: null,
    pending_events: [],
    pending: { steers: [], queue: [] },
    jobs: [],
    ...data,
  });
}

function renderChatHook(
  overrides?: Partial<Parameters<typeof useChat>[0]>,
  remoteConfig?: Parameters<typeof useChat>[1],
  onRestore?: Parameters<typeof useChat>[2],
) {
  return renderHook(() =>
    useChat(
      {
        provider: "",
        model: "",
        cwd: "/workspace/a",
        reasoningEfforts: {},
        ...overrides,
      },
      remoteConfig,
      onRestore,
    ),
  );
}

type MockResponse = Response | ((init?: RequestInit) => Promise<Response> | Response);

function mockFetch(routes: Record<string, MockResponse>) {
  // Match longest prefix first so specific sub-routes never depend on key order.
  const entries = Object.entries(routes).sort(([a], [b]) => b.length - a.length);
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    for (const [prefix, response] of entries) {
      if (!url.startsWith(prefix)) continue;
      if (typeof response === "function") {
        return response(init);
      }
      return response.clone();
    }
    throw new Error(`Unexpected fetch: ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** What the server hands back for a sent message that carried nothing extra. */
const acceptedMessage = {
  role: "user",
  content: [{ type: "text", text: "hello" }],
};

/** Mock a workspace with no saved sessions and a `/api/chat` run that finishes immediately. */
function mockImmediateChat(runId = "run-1") {
  return mockFetch({
    "/api/sessions?cwd=": createJsonResponse({ sessions: [] }),
    "/api/chat": (init) => {
      const sessionId = JSON.parse(String(init?.body)).session_id as string;
      return createJsonResponse({
        run: { id: runId, session_id: sessionId, kind: "chat", status: "running", last_seq: 0 },
        session: { id: sessionId, title: "Draft" },
        message: acceptedMessage,
      });
    },
    [`/api/runs/${runId}/stream?after=0`]: sseResponse("data: [DONE]\n\n"),
  });
}

describe("useChat", () => {
  beforeEach(() => {
    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({ sessions: [] }),
    });
  });

  it("creates a draft session when the workspace has no saved sessions", async () => {
    const { result } = renderChatHook();

    await waitFor(() => {
      expect(result.current.sessions).toHaveLength(1);
    });

    expect(result.current.activeSession.isDraft).toBe(true);
    expect(result.current.sessions[0]?.id).toBe(result.current.activeSession.id);
    expect(result.current.messages).toEqual([]);
    expect(result.current.loading).toBe(false);
  });

  it("falls back to the latest session when the stored active session is missing", async () => {
    saveActiveSession("/workspace/a", "deleted-session");
    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [
          { id: "session-2", title: "Latest" },
          { id: "session-1", title: "Older" },
        ],
      }),
      "/api/sessions/session-2": createSessionResponse({
        session: { id: "session-2", title: "Latest" },
        messages: [{ role: "assistant", content: [{ type: "text", text: "latest reply" }] }],
      }),
    });

    const { result } = renderChatHook();

    await waitFor(() => {
      expect(result.current.activeSession.id).toBe("session-2");
      expect(result.current.messages).toHaveLength(1);
    });
    expect(loadActiveSession("/workspace/a")).toBe("session-2");
  });

  it("sends auto as an explicit reasoning effort override", async () => {
    const fetchMock = mockImmediateChat("run-auto");
    const { result } = renderChatHook(
      {
        provider: "anthropic",
        model: "claude-sonnet-5",
        reasoningEfforts: { "anthropic/claude-sonnet-5": "auto" },
      },
      {
        providers: {
          anthropic: {
            name: "anthropic",
            models: ["claude-sonnet-5"],
            reasoning_efforts: { "claude-sonnet-5": ["low"] },
            image_input_models: [],
            pdf_input_models: [],
          },
        },
      },
    );
    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    await act(async () => {
      await result.current.send({ text: "hello", workspaceFiles: [] });
    });
    await waitFor(() => expect(result.current.loading).toBe(false));

    const chatCall = fetchMock.mock.calls.find(([url]) => url === "/api/chat");
    expect(JSON.parse(String(chatCall?.[1]?.body)).reasoning_effort).toBe("auto");
  });

  it("sends text attachments as attachment text blocks", async () => {
    const fetchMock = mockImmediateChat();
    const { result } = renderChatHook({
      provider: "anthropic",
      model: "claude-sonnet-4-6",
    });

    await waitFor(() => expect(result.current.sessions).toHaveLength(1));
    const draftId = result.current.activeSession.id;

    await act(async () => {
      await result.current.send({ text: "check this", workspaceFiles: [] }, [
        { id: "file-1", kind: "text", name: "main.py", text: 'print("ok")' },
      ]);
    });
    await waitFor(() => expect(result.current.loading).toBe(false));

    const chatCall = fetchMock.mock.calls.find(([url]) => url === "/api/chat");
    expect(chatCall).toBeTruthy();
    expect(JSON.parse(String(chatCall?.[1]?.body))).toEqual({
      session_id: draftId,
      provider: "anthropic",
      model: "claude-sonnet-4-6",
      cwd: "/workspace/a",
      input: [
        { type: "text", text: "check this" },
        {
          type: "text",
          text: 'print("ok")',
          name: "main.py",
          is_attachment: true,
        },
      ],
    });
  });

  it("sends inline workspace references as path blocks, deduplicated", async () => {
    const fetchMock = mockImmediateChat();
    const { result } = renderChatHook({
      provider: "anthropic",
      model: "claude-sonnet-4-6",
    });

    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    await act(async () => {
      await result.current.send({
        text: "compare @src/a.ts and @src/a.ts with @logo.png",
        workspaceFiles: [
          { path: "src/a.ts", name: "a.ts", kind: "text" },
          { path: "src/a.ts", name: "a.ts", kind: "text" },
          { path: "logo.png", name: "logo.png", kind: "image" },
        ],
      });
    });
    await waitFor(() => expect(result.current.loading).toBe(false));

    const chatCall = fetchMock.mock.calls.find(([url]) => url === "/api/chat");
    expect(JSON.parse(String(chatCall?.[1]?.body)).input).toEqual([
      { type: "text", text: "compare @src/a.ts and @src/a.ts with @logo.png" },
      { type: "text", path: "src/a.ts", name: "src/a.ts", is_attachment: true },
      {
        type: "image",
        path: "logo.png",
        name: "logo.png",
        is_attachment: true,
      },
    ]);
  });

  it("sends document data without keeping it in UI messages", async () => {
    const fetchMock = mockImmediateChat();
    const { result } = renderChatHook({
      provider: "xiaomi",
      model: "mimo-v2.5-pro",
    });

    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    await act(async () => {
      await result.current.send({ text: "summarize", workspaceFiles: [] }, [
        {
          id: "file-1",
          kind: "document",
          name: "report.pdf",
          mime_type: "application/pdf",
          data: "large-pdf-base64",
        },
      ]);
    });
    await waitFor(() => expect(result.current.loading).toBe(false));

    const chatCall = fetchMock.mock.calls.find(([url]) => url === "/api/chat");
    expect(JSON.parse(String(chatCall?.[1]?.body)).input[1]).toEqual({
      type: "document",
      data: "large-pdf-base64",
      name: "report.pdf",
    });

    const userMessage = result.current.messages.find(
      (message): message is ChatMessage => isChatMessage(message) && message.role === "user",
    );
    expect(userMessage?.content[1]).toEqual({
      type: "document",
      data: "",
      mime_type: "application/pdf",
      name: "report.pdf",
      renderKey: "user:0:1",
    });
  });

  it("attaches to an existing chat run after rolling back a rejected send", async () => {
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({ sessions: [] }),
      "/api/chat": createJsonResponse(
        {
          detail: {
            message: "session already has a running task",
            run: {
              id: "run-existing",
              session_id: "session-existing",
              kind: "chat",
              status: "running",
              last_seq: 7,
            },
          },
        },
        409,
      ),
      "/api/runs/run-existing/stream?after=7": sseResponse(
        'data: {"type":"text","delta":"existing output","seq":8}\n\ndata: [DONE]\n\n',
      ),
    });
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    let accepted!: boolean;
    await act(async () => {
      accepted = await result.current.send({
        text: "new request",
        workspaceFiles: [],
      });
    });

    expect(accepted).toBe(false);
    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.messages).toHaveLength(1);
    });
    expect(expectChat(result.current.messages[0]).content[0]).toMatchObject({
      type: "text",
      text: "existing output",
    });
    expect(
      fetchMock.mock.calls.some(([url]) => url === "/api/runs/run-existing/stream?after=7"),
    ).toBe(true);
  });

  it("restores the original history when a rewind send is rejected", async () => {
    saveActiveSession("/workspace/a", "session-1");
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-1", title: "Persisted" }],
      }),
      "/api/sessions/session-1": createSessionResponse({
        session: { id: "session-1", title: "Persisted" },
        messages: [
          { role: "user", content: [{ type: "text", text: "original" }] },
          {
            role: "assistant",
            content: [{ type: "text", text: "original answer" }],
          },
        ],
      }),
      "/api/chat": createJsonResponse({ detail: "rewind rejected" }, 400),
    });
    const { result } = renderChatHook();
    await waitFor(() => {
      expect(result.current.messages).toHaveLength(2);
    });

    await act(async () => {
      await result.current.rewindAndSend(0, "replacement");
    });

    expect(result.current.loading).toBe(false);
    expect(result.current.messages).toHaveLength(2);
    expect(expectChat(result.current.messages[0]).content[0]).toMatchObject({
      type: "text",
      text: "original",
    });
    const restoredAnswer = expectChat(result.current.messages[1]);
    expect(restoredAnswer.content).toEqual([
      expect.objectContaining({ type: "text", text: "original answer" }),
    ]);
    // The rejection stays off the restored turn, which completed.
    expect(restoredAnswer.meta).toBeUndefined();
    expect(restoredAnswer.interruption).toBeUndefined();
    expect(result.current.sendError).toBe("rewind rejected");

    const chatCall = fetchMock.mock.calls.find(([url]) => url === "/api/chat");
    expect(JSON.parse(String(chatCall?.[1]?.body))).toEqual({
      session_id: "session-1",
      message: "replacement",
      rewind_to: 0,
      cwd: "/workspace/a",
    });
  });

  it("replays a fresh snapshot and streams the rest of the reply after a drop", async () => {
    saveActiveSession("/workspace/a", "session-2");
    const snapshot = (lastSeq: number, pendingEvents: unknown[]) =>
      createSessionResponse({
        session: { id: "session-2", title: "Running" },
        messages: [
          {
            role: "user",
            content: [
              {
                type: "text",
                text: '<file name="main.py">\nprint("ok")\n</file>',
                meta: { attachment: true, path: "main.py" },
              },
            ],
          },
        ],
        active_run: {
          id: "run-2",
          session_id: "session-2",
          kind: "chat",
          status: "running",
          last_seq: lastSeq,
        },
        pending_events: pendingEvents,
      });
    const session = vi
      .fn()
      .mockReturnValueOnce(snapshot(0, []))
      .mockReturnValueOnce(
        snapshot(3, [
          { type: "text", delta: "look", seq: 1 },
          { type: "text", delta: "s ", seq: 2 },
        ]),
      );
    const first = openStream();
    first.emit({ type: "text", delta: "look", seq: 1 });
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-2", title: "Running" }],
      }),
      "/api/sessions/session-2": () => session(),
      "/api/runs/run-2/stream?after=0": first.response,
      "/api/runs/run-2/stream?after=2": sseResponse(
        'data: {"type":"text","delta":"good","seq":3}\n\ndata: [DONE]\n\n',
      ),
    });

    const { result } = renderChatHook();
    await waitFor(() =>
      expect(result.current.messages.at(-1)).toMatchObject({
        role: "assistant",
        content: [{ type: "text", text: "look" }],
      }),
    );
    first.drop();

    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(
      fetchMock.mock.calls.map(([url]) => url).filter((url) => String(url).includes("/stream")),
    ).toEqual(["/api/runs/run-2/stream?after=0", "/api/runs/run-2/stream?after=2"]);
    expect(result.current.messages).toMatchObject([
      { role: "user", content: [{ type: "text", meta: { attachment: true, path: "main.py" } }] },
      { role: "assistant", content: [{ type: "text", text: "looks good" }] },
    ]);
  });

  it.each([
    ["the stream request fails", () => Promise.reject(new TypeError("network down"))],
    [
      "the stream ends without [DONE]",
      () => sseResponse(`data: ${JSON.stringify({ type: "text", delta: "hel", seq: 1 })}\n\n`),
    ],
  ])("marks the turn failed when %s and the session cannot be reloaded", async (_, stream) => {
    saveActiveSession("/workspace/a", "session-2");
    const session = vi
      .fn()
      .mockReturnValueOnce(
        createSessionResponse({
          session: { id: "session-2", title: "Running" },
          messages: [{ role: "user", content: [{ type: "text", text: "run" }] }],
          active_run: {
            id: "run-2",
            session_id: "session-2",
            kind: "chat",
            status: "running",
            last_seq: 0,
          },
        }),
      )
      .mockReturnValue(createJsonResponse({ detail: "boom" }, 500));
    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-2", title: "Running" }],
      }),
      "/api/sessions/session-2": () => session(),
      "/api/runs/run-2/stream?after=0": stream,
    });

    const { result } = renderChatHook();

    await waitFor(() => expect(session).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(expectChat(result.current.messages.at(-1)).meta).toMatchObject({
      stop_reason: "error",
      error: "Stream disconnected. Reload the session to resume.",
    });
  });

  it("uses the latest cumulative usage and clears unknown context", async () => {
    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-2", title: "Running" }],
      }),
      "/api/sessions/session-2": createSessionResponse({
        session: { id: "session-2", title: "Running" },
        messages: [
          { role: "user", content: [{ type: "text", text: "before" }] },
          {
            role: "assistant",
            content: [{ type: "text", text: "previous" }],
            meta: {
              context_window: 100_000,
              usage: { total_tokens: 500 },
            },
          },
          { role: "user", content: [{ type: "text", text: "go" }] },
        ],
        session_cost: { total: 0.4 },
        active_run: {
          id: "run-2",
          session_id: "session-2",
          kind: "chat",
          status: "running",
          last_seq: 3,
        },
        pending_events: [
          { type: "text", delta: "hi", seq: 1 },
          {
            type: "usage",
            context_tokens: 1_000,
            context_window: 100_000,
            turn_usage: { input_tokens: 900, output_tokens: 100 },
            turn_cost: { input: 0.006, output: 0.004, total: 0.01 },
            session_usage: { input_tokens: 900, output_tokens: 100 },
            session_cost: { total: 0.41 },
            seq: 2,
          },
          {
            type: "usage",
            context_window: 100_000,
            turn_usage: { input_tokens: 1_800, output_tokens: 200 },
            seq: 3,
          },
        ],
      }),
      "/api/runs/run-2/stream?after=3": sseResponse("data: [DONE]\n\n"),
    });

    const { result } = renderChatHook();

    await waitFor(() => {
      expect(result.current.messages).toHaveLength(4);
      expect(result.current.loading).toBe(false);
    });

    // The snapshot's totals are current; replayed events do not replace them.
    expect(result.current.sessionUsage).toEqual({ cost: { total: 0.4 } });
    expect(result.current.currentContext).toBeNull();
    expect(expectChat(result.current.messages[3]).stats).toEqual({
      input_tokens: 1_800,
      output_tokens: 200,
      context_window: 100_000,
    });
  });

  it("ignores stale selected history when switching sessions again", async () => {
    saveActiveSession("/workspace/a", "session-1");

    let resolveSession2!: (response: Response) => void;
    const session2Response = new Promise<Response>((resolve) => {
      resolveSession2 = resolve;
    });
    let resolveSession3!: (response: Response) => void;
    const session3Response = new Promise<Response>((resolve) => {
      resolveSession3 = resolve;
    });

    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [
          { id: "session-3", title: "Third" },
          { id: "session-2", title: "Second" },
          { id: "session-1", title: "First" },
        ],
      }),
      "/api/sessions/session-1": createSessionResponse({
        session: { id: "session-1", title: "First" },
        messages: [
          {
            role: "assistant",
            content: [{ type: "text", text: "first session" }],
          },
        ],
      }),
      "/api/sessions/session-2": () => session2Response,
      "/api/sessions/session-3": () => session3Response,
    });

    const { result } = renderChatHook();

    await waitFor(() => {
      expect(result.current.activeSession.id).toBe("session-1");
      expect(result.current.messages).toHaveLength(1);
    });

    let selectSession2!: Promise<void>;
    act(() => {
      selectSession2 = result.current.selectSession("session-2");
    });

    expect(result.current.activeSession.id).toBe("session-2");
    expect(result.current.messages).toEqual([]);
    expect(result.current.messageSessionId).toBe("session-2");

    let selectSession3!: Promise<void>;
    act(() => {
      selectSession3 = result.current.selectSession("session-3");
    });

    expect(result.current.activeSession.id).toBe("session-3");
    expect(result.current.messages).toEqual([]);
    expect(result.current.messageSessionId).toBe("session-3");

    await act(async () => {
      resolveSession2(
        createSessionResponse({
          session: { id: "session-2", title: "Second" },
          messages: [
            {
              role: "assistant",
              content: [{ type: "text", text: "second session" }],
            },
          ],
        }),
      );
      await selectSession2;
    });

    expect(result.current.activeSession.id).toBe("session-3");
    expect(result.current.messages).toEqual([]);
    expect(result.current.messageSessionId).toBe("session-3");

    await act(async () => {
      resolveSession3(
        createSessionResponse({
          session: { id: "session-3", title: "Third" },
          messages: [
            {
              role: "assistant",
              content: [{ type: "text", text: "third session" }],
            },
          ],
        }),
      );
      await selectSession3;
    });

    await waitFor(() => {
      expect(result.current.messageSessionId).toBe("session-3");
      expect(result.current.messages).toHaveLength(1);
    });
    expect(expectChat(result.current.messages[0]).content[0]).toEqual({
      type: "text",
      text: "third session",
      renderKey: "assistant:0:0",
    });
  });

  it.each([
    {
      label: "the latest active session and loads the previous session in history",
      initialSessions: [
        { id: "session-2", title: "Second" },
        { id: "session-1", title: "First" },
      ],
      deletedId: "session-2",
      nextId: "session-1",
      nextTitle: "First",
      nextText: "first session",
      remainingIds: ["session-1"],
    },
    {
      label: "the oldest active session and loads the nearest newer session",
      initialSessions: [
        { id: "session-3", title: "Third" },
        { id: "session-2", title: "Second" },
        { id: "session-1", title: "First" },
      ],
      deletedId: "session-1",
      nextId: "session-2",
      nextTitle: "Second",
      nextText: "second session",
      remainingIds: ["session-3", "session-2"],
    },
  ])(
    "deletes $label",
    async ({ initialSessions, deletedId, nextId, nextTitle, nextText, remainingIds }) => {
      saveActiveSession("/workspace/a", deletedId);
      const deletedTitle = initialSessions.find((session) => session.id === deletedId)?.title ?? "";

      mockFetch({
        "/api/sessions?cwd=": createJsonResponse({ sessions: initialSessions }),
        [`/api/sessions/${deletedId}`]: (init?: RequestInit) =>
          init?.method === "DELETE"
            ? new Response(null, { status: 200 })
            : createSessionResponse({
                session: { id: deletedId, title: deletedTitle },
                messages: [{ role: "assistant", content: [{ type: "text", text: "to delete" }] }],
              }),
        [`/api/sessions/${nextId}`]: createSessionResponse({
          session: { id: nextId, title: nextTitle },
          messages: [{ role: "assistant", content: [{ type: "text", text: nextText }] }],
        }),
      });

      const { result } = renderChatHook();

      await waitFor(() => {
        expect(result.current.activeSession.id).toBe(deletedId);
        expect(result.current.messages).toHaveLength(1);
      });

      await act(async () => {
        await result.current.deleteSession(deletedId);
      });

      await waitFor(() => {
        expect(result.current.activeSession.id).toBe(nextId);
        expect(result.current.sessions.map((session) => session.id)).toEqual(remainingIds);
        expect(expectChat(result.current.messages[0]).content[0]).toEqual({
          type: "text",
          text: nextText,
          renderKey: "assistant:0:0",
        });
      });

      expect(loadActiveSession("/workspace/a")).toBe(nextId);
    },
  );

  it("deletes the last active session and falls back to a draft", async () => {
    saveActiveSession("/workspace/a", "session-1");

    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-1", title: "Only Session" }],
      }),
      "/api/sessions/session-1": (init?: RequestInit) =>
        init?.method === "DELETE"
          ? new Response(null, { status: 200 })
          : createSessionResponse({
              session: { id: "session-1", title: "Only Session" },
              messages: [
                {
                  role: "assistant",
                  content: [{ type: "text", text: "only session" }],
                },
              ],
            }),
    });

    const { result } = renderChatHook();

    await waitFor(() => {
      expect(result.current.activeSession.id).toBe("session-1");
      expect(result.current.messages).toHaveLength(1);
    });

    await act(async () => {
      await result.current.deleteSession("session-1");
    });

    await waitFor(() => {
      expect(result.current.activeSession.isDraft).toBe(true);
      expect(result.current.sessions).toHaveLength(1);
      expect(result.current.sessions[0]?.id).toBe(result.current.activeSession.id);
      expect(result.current.messages).toEqual([]);
    });

    expect(loadActiveSession("/workspace/a")).toBe("");
  });

  it("replays a pending permission request and keeps it through decide until permission_resolved", async () => {
    const live = openStream();
    let decideAttempts = 0;
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-3", title: "Awaiting" }],
      }),
      "/api/sessions/session-3": createSessionResponse({
        session: { id: "session-3", title: "Awaiting" },
        messages: [],
        active_run: {
          id: "run-3",
          session_id: "session-3",
          kind: "chat",
          status: "running",
          last_seq: 1,
        },
        pending_events: [
          {
            type: "permission_request",
            seq: 1,
            request_id: "req-1",
            tool_use_id: "call-1",
            tool_name: "bash",
            preview: "pnpm install",
            agent: "Set up the project",
            script: "Install dependencies",
          },
        ],
      }),
      "/api/runs/run-3/stream?after=1": live.response,
      "/api/runs/run-3/decide": () => {
        decideAttempts += 1;
        return decideAttempts === 1
          ? new Response(JSON.stringify({ detail: "server error" }), { status: 500 })
          : createJsonResponse({ status: "ok" });
      },
    });

    const { result } = renderChatHook();
    await waitFor(() => {
      expect(result.current.pendingPermission).toEqual({
        request_id: "req-1",
        tool_use_id: "call-1",
        tool_name: "bash",
        preview: "pnpm install",
        agent: "Set up the project",
        script: "Install dependencies",
      });
    });

    // A failed POST must keep the prompt visible, expose an error, and allow retry.
    await act(async () => {
      await result.current.decidePermission("allow");
    });
    expect(result.current.pendingPermission?.request_id).toBe("req-1");
    expect(result.current.permissionDecision).toBeNull();
    expect(result.current.permissionError).toBe("server error. Try again.");

    await act(async () => {
      await result.current.decidePermission("allow");
    });
    expect(result.current.permissionDecision).toBe("allow");
    expect(result.current.permissionError).toBeNull();

    // A duplicate click before permission_resolved is ignored.
    await act(async () => {
      await result.current.decidePermission("deny");
    });

    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/decide"))).toEqual([
      [
        "/api/runs/run-3/decide",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: '{"request_id":"req-1","decision":"allow"}',
        },
      ],
      [
        "/api/runs/run-3/decide",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: '{"request_id":"req-1","decision":"allow"}',
        },
      ],
    ]);
    expect(result.current.pendingPermission?.request_id).toBe("req-1");

    live.emit({
      type: "permission_resolved",
      seq: 2,
      request_id: "req-1",
      decision: "allow",
    });
    await waitFor(() => expect(result.current.pendingPermission).toBeNull());
    expect(result.current.permissionDecision).toBeNull();
    expect(result.current.permissionCount).toBe(0);

    live.end();
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("tracks queued permissionCount and guards concurrent in-flight decide requests", async () => {
    const live = openStream();
    let resolveDecide!: (response: Response) => void;
    const decidePromise = new Promise<Response>((resolve) => {
      resolveDecide = resolve;
    });
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-3", title: "Parallel" }],
      }),
      "/api/sessions/session-3": createSessionResponse({
        session: { id: "session-3", title: "Parallel" },
        messages: [],
        active_run: {
          id: "run-3",
          session_id: "session-3",
          kind: "chat",
          status: "running",
          last_seq: 2,
        },
        pending_events: [
          {
            type: "permission_request",
            seq: 1,
            request_id: "req-1",
            tool_use_id: "call-1",
            tool_name: "bash",
            preview: "ls",
          },
          {
            type: "permission_request",
            seq: 2,
            request_id: "req-2",
            tool_use_id: "call-2",
            tool_name: "bash",
            preview: "pwd",
          },
        ],
      }),
      "/api/runs/run-3/stream?after=2": live.response,
      "/api/runs/run-3/decide": () => decidePromise,
    });

    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.permissionCount).toBe(2));
    expect(result.current.pendingPermission?.request_id).toBe("req-1");

    // Two concurrent calls for the same request_id send only one POST.
    let first!: Promise<void>;
    let second!: Promise<void>;
    act(() => {
      first = result.current.decidePermission("allow");
      second = result.current.decidePermission("allow");
    });
    expect(result.current.permissionDecision).toBe("allow");
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/decide"))).toHaveLength(1);

    await act(async () => {
      resolveDecide(createJsonResponse({ status: "ok" }));
      await Promise.all([first, second]);
    });
    expect(result.current.permissionDecision).toBe("allow");

    // Resolving req-1 advances to req-2 with a fresh unlocked state.
    live.emit({
      type: "permission_resolved",
      seq: 3,
      request_id: "req-1",
      decision: "allow",
    });
    await waitFor(() => expect(result.current.pendingPermission?.request_id).toBe("req-2"));
    expect(result.current.permissionCount).toBe(1);
    expect(result.current.permissionDecision).toBeNull();

    live.end();
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("stops unfinished tools and clears permissions on a live cancelled event", async () => {
    saveActiveSession("/workspace/a", "session-2");
    const live = openStream();
    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-2", title: "Running" }],
      }),
      "/api/sessions/session-2": createSessionResponse({
        session: { id: "session-2", title: "Running" },
        messages: [{ role: "user", content: [{ type: "text", text: "run" }] }],
        active_run: {
          id: "run-2",
          session_id: "session-2",
          kind: "chat",
          status: "running",
          last_seq: 0,
        },
      }),
      "/api/runs/run-2/stream?after=0": live.response,
    });

    const { result } = renderChatHook();
    await waitFor(() => {
      expect(result.current.activeSession.id).toBe("session-2");
      expect(result.current.loading).toBe(true);
    });

    live.emit(
      { seq: 1, type: "tool_start", tool_call: { id: "call-1", name: "bash", input: {} } },
      {
        seq: 2,
        type: "permission_request",
        request_id: "req-1",
        tool_use_id: "call-1",
        tool_name: "bash",
        preview: "ls",
      },
    );
    await waitFor(() => {
      expect(result.current.pendingPermission?.request_id).toBe("req-1");
    });
    expect(expectChat(result.current.messages[1]).content[0]).toMatchObject({
      type: "tool_use",
      runtime: { pending: true },
    });

    live.end({ seq: 3, type: "cancelled" });

    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.pendingPermission).toBeNull();
    const assistant = expectChat(result.current.messages[1]);
    expect(assistant.content.filter((block) => block.type === "text")).toEqual([]);
    expect(assistant.content[0]).toMatchObject({
      type: "tool_use",
      runtime: { pending: false, isError: true },
    });
  });

  it("preserves tool cleanup results when replaying a cancelled run", async () => {
    saveActiveSession("/workspace/a", "session-2");
    mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-2", title: "Running" }],
      }),
      "/api/sessions/session-2": createSessionResponse({
        session: { id: "session-2", title: "Running" },
        messages: [{ role: "user", content: [{ type: "text", text: "run" }] }],
        active_run: {
          id: "run-2",
          session_id: "session-2",
          kind: "chat",
          status: "running",
          last_seq: 4,
        },
        pending_events: [
          {
            type: "tool_start",
            seq: 1,
            tool_call: { id: "call-1", name: "bash", input: {} },
          },
          {
            type: "permission_request",
            seq: 2,
            request_id: "req-1",
            tool_use_id: "call-1",
            tool_name: "bash",
            preview: "ls",
          },
          {
            type: "tool_done",
            seq: 3,
            tool_use_id: "call-1",
            output: "partial\nerror: cancelled",
            is_error: true,
          },
          { type: "cancelled", seq: 4 },
        ],
      }),
      "/api/runs/run-2/stream?after=4": sseResponse("data: [DONE]\n\n"),
    });

    const { result } = renderChatHook();
    await waitFor(() => {
      expect(result.current.messages).toHaveLength(2);
      expect(result.current.loading).toBe(false);
    });
    expect(result.current.pendingPermission).toBeNull();
    const assistant = expectChat(result.current.messages[1]);
    expect(assistant.content.filter((block) => block.type === "text")).toEqual([]);
    expect(assistant.content[0]).toMatchObject({
      type: "tool_use",
      runtime: {
        pending: false,
        isError: true,
        finalOutput: "partial\nerror: cancelled",
      },
    });
  });

  it("stops the run named by a start request that was in flight at Stop", async () => {
    saveActiveSession("/workspace/a", "session-1");
    let respond!: () => void;
    const prior = { role: "user", content: [{ type: "text", text: "earlier" }] };
    const idle = (messages: unknown[]) =>
      createSessionResponse({
        session: { id: "session-1", title: "Saved" },
        messages,
      });
    const session = vi
      .fn()
      .mockReturnValueOnce(idle([prior]))
      .mockReturnValue(idle([prior, { role: "user", content: [{ type: "text", text: "hi" }] }]));
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-1", title: "Saved" }],
      }),
      "/api/sessions/session-1": () => session(),
      "/api/chat": () =>
        new Promise<Response>((resolve) => {
          respond = () =>
            resolve(
              createJsonResponse({
                run: {
                  id: "run-1",
                  session_id: "session-1",
                  kind: "chat",
                  status: "running",
                  last_seq: 0,
                },
                session: { id: "session-1", title: "Saved" },
                message: acceptedMessage,
              }),
            );
        }),
      "/api/runs/run-1/stream": () => new Promise<Response>(() => {}),
      "/api/runs/run-1/cancel": createJsonResponse({ status: "ok" }),
    });
    const cancelled = () => fetchMock.mock.calls.some(([url]) => url === "/api/runs/run-1/cancel");
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.messages).toHaveLength(1));

    act(() => {
      void result.current.send({ text: "hi", workspaceFiles: [] });
    });
    act(() => result.current.cancel());
    // Nothing to stop yet: the turn stays busy until its run is known.
    expect(result.current.loading).toBe(true);
    expect(cancelled()).toBe(false);

    await act(async () => respond());
    await waitFor(() => expect(cancelled()).toBe(true));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.messages).toHaveLength(2);
    expect(expectChat(result.current.messages[1]).content[0]).toMatchObject({
      type: "text",
      text: "hi",
    });
  });

  it("follows a newer send when the abandoned one answers first", async () => {
    const responders: Array<() => void> = [];
    const chatResponse = (runId: string, sessionId: string) =>
      createJsonResponse({
        run: { id: runId, session_id: sessionId, kind: "chat", status: "running", last_seq: 0 },
        session: { id: sessionId, title: "Draft" },
        message: acceptedMessage,
      });
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({ sessions: [] }),
      "/api/chat": (init) => {
        const sessionId = JSON.parse(String(init?.body)).session_id as string;
        const runId = `run-${responders.length + 1}`;
        return new Promise<Response>((resolve) => {
          responders.push(() => resolve(chatResponse(runId, sessionId)));
        });
      },
      "/api/runs/run-1/stream": () => new Promise<Response>(() => {}),
      "/api/runs/run-2/stream": sseResponse("data: [DONE]\n\n"),
    });
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.sessions).toHaveLength(1));

    act(() => {
      void result.current.send({ text: "first", workspaceFiles: [] });
    });
    act(() => result.current.createSession());
    const secondSessionId = result.current.activeSession.id;
    let second!: Promise<boolean>;
    act(() => {
      second = result.current.send({ text: "second", workspaceFiles: [] });
    });

    await act(async () => responders[0]?.());
    await act(async () => responders[1]?.());

    await expect(second).resolves.toBe(true);
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.activeSession.id).toBe(secondSessionId);
    expect(
      fetchMock.mock.calls.some(([url]) => String(url).startsWith("/api/runs/run-1/stream")),
    ).toBe(false);
  });

  describe("compaction", () => {
    const COMPACT_SESSION = {
      session: { id: "session-c", title: "Long chat" },
      messages: [
        { role: "user", content: [{ type: "text", text: "hello" }] },
        {
          role: "assistant",
          content: [{ type: "text", text: "hi there" }],
          meta: {
            context_window: 100_000,
            usage: { total_tokens: 80_000 },
          },
        },
      ],
    };
    const COMPACT_RUN = {
      id: "run-c",
      session_id: "session-c",
      kind: "compact",
      status: "running",
      last_seq: 0,
    };

    function mockCompactSessionRoutes(
      routes: Record<string, MockResponse>,
      sessionResponse: MockResponse = createSessionResponse(COMPACT_SESSION),
    ) {
      saveActiveSession("/workspace/a", "session-c");
      return mockFetch({
        "/api/sessions?cwd=": createJsonResponse({
          sessions: [{ id: "session-c", title: "Long chat" }],
        }),
        "/api/sessions/session-c": sessionResponse,
        ...routes,
      });
    }

    it("reloads the persisted marker and session cost after compaction", async () => {
      let sessionState = {
        ...COMPACT_SESSION,
        session_usage: { input_tokens: 1_000, output_tokens: 100 },
        session_cost: { total: 0.4 },
      };
      const fetchMock = mockCompactSessionRoutes(
        {
          "/api/sessions/session-c/compact": createJsonResponse({ run: COMPACT_RUN }),
          "/api/runs/run-c/stream?after=0": () => {
            sessionState = {
              ...sessionState,
              messages: [...sessionState.messages, { role: "compact", content: [] }],
              session_usage: { input_tokens: 1_200, output_tokens: 150 },
              session_cost: { total: 0.41 },
            };
            return sseResponse('data: {"seq":1,"type":"compact"}\n\ndata: [DONE]\n\n');
          },
        },
        () => createSessionResponse(sessionState),
      );

      const { result } = renderChatHook({ provider: "anthropic", model: "m1" });
      await waitFor(() => {
        expect(result.current.messages).toHaveLength(2);
        expect(result.current.sessionUsage).toEqual({
          input_tokens: 1_000,
          output_tokens: 100,
          cost: { total: 0.4 },
        });
        expect(result.current.currentContext).toEqual({
          tokens: 80_000,
          window: 100_000,
        });
      });

      let compactPromise!: Promise<boolean>;
      act(() => {
        compactPromise = result.current.compactSession();
      });

      // Busy as a compact run, with no optimistic user/assistant turn.
      expect(result.current.runKind).toBe("compact");
      expect(result.current.loading).toBe(true);
      expect(result.current.messages).toHaveLength(2);

      await act(async () => {
        await compactPromise;
      });
      await waitFor(() => {
        expect(result.current.loading).toBe(false);
        expect(result.current.messages).toHaveLength(3);
      });

      const marker = result.current.messages[2];
      expect(marker && isCompactMarker(marker)).toBe(true);
      expect(result.current.sessionUsage).toEqual({
        input_tokens: 1_200,
        output_tokens: 150,
        cost: { total: 0.41 },
      });
      expect(result.current.currentContext).toBeNull();
      expect(result.current.compactError).toBeNull();

      const compactCall = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/compact"));
      expect(JSON.parse(String(compactCall?.[1]?.body))).toEqual({
        provider: "anthropic",
        model: "m1",
      });
    });

    it.each([
      {
        event: { type: "error", message: "compaction produced no response" },
        expectedError: "compaction produced no response",
      },
      { event: { type: "cancelled" }, expectedError: null },
    ])("handles compact $event.type without changing history", async ({ event, expectedError }) => {
      mockCompactSessionRoutes({
        "/api/sessions/session-c/compact": createJsonResponse({ run: COMPACT_RUN }),
        "/api/runs/run-c/stream?after=0": sseResponse(
          `data: ${JSON.stringify({ seq: 1, ...event })}\n\ndata: [DONE]\n\n`,
        ),
      });

      const { result } = renderChatHook();
      await waitFor(() => expect(result.current.messages).toHaveLength(2));

      await act(async () => {
        await result.current.compactSession();
      });
      await waitFor(() => expect(result.current.loading).toBe(false));

      expect(result.current.compactError).toBe(expectedError);
      expect(result.current.messages).toHaveLength(2);
      expect(expectChat(result.current.messages[1]).content[0]).toMatchObject({
        type: "text",
        text: "hi there",
      });
    });

    it("surfaces nothing-to-compact from the start request without a run", async () => {
      mockCompactSessionRoutes({
        "/api/sessions/session-c/compact": createJsonResponse(
          { detail: "nothing to compact" },
          400,
        ),
      });

      const { result } = renderChatHook();
      await waitFor(() => expect(result.current.messages).toHaveLength(2));

      let accepted!: boolean;
      await act(async () => {
        accepted = await result.current.compactSession();
      });

      expect(accepted).toBe(false);
      expect(result.current.runKind).toBeNull();
      expect(result.current.compactError).toBe("nothing to compact");
      expect(result.current.messages).toHaveLength(2);
    });

    it("restores compacting state after refresh without optimistic messages", async () => {
      mockCompactSessionRoutes(
        {
          // Keep the run open so the restored state stays observable.
          "/api/runs/run-c/stream?after=0": () => new Promise<Response>(() => {}),
        },
        createSessionResponse({ ...COMPACT_SESSION, active_run: COMPACT_RUN }),
      );

      const { result } = renderChatHook();

      await waitFor(() => {
        expect(result.current.runKind).toBe("compact");
        expect(result.current.messages).toHaveLength(2);
      });
      expect(result.current.compactError).toBeNull();
    });

    it("attaches to the existing run kind on a 409 compact start", async () => {
      mockCompactSessionRoutes({
        "/api/sessions/session-c/compact": createJsonResponse(
          {
            detail: {
              message: "session already has a running task",
              run: { ...COMPACT_RUN, id: "run-x", kind: "chat" },
            },
          },
          409,
        ),
        "/api/runs/run-x/stream?after=0": () => new Promise<Response>(() => {}),
      });

      const { result } = renderChatHook();
      await waitFor(() => expect(result.current.messages).toHaveLength(2));

      await act(async () => {
        await result.current.compactSession();
      });

      await waitFor(() => expect(result.current.runKind).toBe("chat"));
    });

    it.each([
      ["starts it", () => createJsonResponse({ run: COMPACT_RUN })],
      [
        "attaches to it",
        () => createJsonResponse({ detail: { message: "busy", run: COMPACT_RUN } }, 409),
      ],
    ])("stops the run a compact request %s once Stop was pressed during it", async (_, answer) => {
      let respond!: () => void;
      const fetchMock = mockCompactSessionRoutes({
        "/api/sessions/session-c/compact": () =>
          new Promise<Response>((resolve) => {
            respond = () => resolve(answer());
          }),
        "/api/runs/run-c/cancel": createJsonResponse({ status: "ok" }),
        "/api/runs/run-c/stream": () => new Promise<Response>(() => {}),
      });
      const cancelled = () =>
        fetchMock.mock.calls.some(([url]) => url === "/api/runs/run-c/cancel");
      const { result } = renderChatHook();
      await waitFor(() => expect(result.current.messages).toHaveLength(2));

      act(() => {
        void result.current.compactSession();
      });
      act(() => result.current.cancel());
      // Nothing to stop yet: the compaction stays busy until its run is known.
      expect(result.current.runKind).toBe("compact");
      expect(cancelled()).toBe(false);

      await act(async () => respond());
      await waitFor(() => expect(cancelled()).toBe(true));
      await waitFor(() => expect(result.current.runKind).toBeNull());
      expect(result.current.messages).toHaveLength(2);
    });

    it("finishes a replayed compact cancellation and reloads idle history", async () => {
      const sessionResponse = vi
        .fn()
        .mockReturnValueOnce(
          createSessionResponse({
            ...COMPACT_SESSION,
            active_run: { ...COMPACT_RUN, last_seq: 1 },
            pending_events: [{ type: "cancelled", seq: 1 }],
          }),
        )
        .mockImplementation(() => createSessionResponse(COMPACT_SESSION));
      mockCompactSessionRoutes(
        {
          "/api/runs/run-c/stream?after=1": sseResponse("data: [DONE]\n\n"),
        },
        sessionResponse,
      );

      const { result } = renderChatHook();
      await waitFor(() => {
        expect(sessionResponse).toHaveBeenCalledTimes(2);
        expect(result.current.runKind).toBeNull();
        expect(result.current.messages).toHaveLength(2);
      });
      expect(result.current.compactError).toBeNull();
    });
  });
});

describe("useChat pending input", () => {
  const RUN = {
    id: "run-2",
    session_id: "session-2",
    kind: "chat" as const,
    status: "running",
    last_seq: 0,
  };
  const pendingMessage = (text: string, inputId: string) => ({
    role: "user",
    content: [{ type: "text", text }],
    meta: { input_id: inputId },
  });

  /** A running session whose stream stays open until the test closes it. */
  function mockRunningSession(
    routes: Record<string, MockResponse>,
    {
      pending = { steers: [], queue: [] },
      reloaded = () => [],
    }: {
      pending?: { steers: unknown[]; queue: unknown[] };
      /** Messages the idle reload shows after the run ended. */
      reloaded?: () => unknown[];
    } = {},
  ) {
    saveActiveSession("/workspace/a", "session-2");
    const live = openStream();
    const running = {
      session: { id: "session-2", title: "Running" },
      messages: [{ role: "user", content: [{ type: "text", text: "run" }] }],
      active_run: RUN,
      pending_events: [],
      pending,
    };
    const session = vi
      .fn()
      .mockReturnValueOnce(createSessionResponse(running))
      .mockImplementation(() =>
        createSessionResponse({
          ...running,
          messages: [...running.messages, ...reloaded()],
          active_run: null,
          pending: { steers: [], queue: [] },
        }),
      );
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-2", title: "Running" }],
      }),
      "/api/sessions/session-2": () => session(),
      "/api/runs/run-2/stream": live.response,
      ...routes,
    });
    return { fetchMock, emit: live.emit, end: live.end, session };
  }

  const calls = (fetchMock: ReturnType<typeof mockFetch>, url: string) =>
    fetchMock.mock.calls.filter(([callUrl]) => String(callUrl) === url);

  it("starts a new segment on user_message and drops the delivered items", async () => {
    const { emit, end } = mockRunningSession(
      {},
      {
        pending: {
          steers: [pendingMessage("use sqlite", "c1")],
          queue: [
            {
              ...pendingMessage("then tests", "c2"),
              content: [
                { type: "text", text: "then tests" },
                {
                  type: "text",
                  text: '<file name="a.md">\nnotes\n</file>',
                  meta: { attachment: true, path: "a.md" },
                },
              ],
            },
          ],
        },
      },
    );
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.loading).toBe(true));
    expect(result.current.pending.steers.map((item) => item.id)).toEqual(["c1"]);
    expect(result.current.pending.steers[0]?.partial).toBeUndefined();
    // The server holds the attachment; the composer can only get the text back.
    expect(result.current.pending.queue).toMatchObject([
      { id: "c2", submission: { text: "then tests" }, partial: true },
    ]);

    emit(
      { seq: 1, type: "tool_start", tool_call: { id: "t1", name: "read", input: {} } },
      { seq: 2, type: "tool_done", tool_use_id: "t1", output: "ok" },
      { seq: 3, type: "usage", turn_usage: { total_tokens: 100 }, turn_duration_ms: 4000 },
      {
        seq: 4,
        type: "user_message",
        message: {
          role: "user",
          content: [{ type: "text", text: "use sqlite" }],
          meta: { steer: true, input_ids: ["c1"] },
        },
      },
      { seq: 5, type: "usage", turn_usage: { total_tokens: 30 } },
    );

    await waitFor(() => expect(result.current.messages).toHaveLength(4));
    expect(result.current.loading).toBe(true);
    expect(result.current.pending.steers).toEqual([]);
    expect(result.current.pending.queue.map((item) => item.id)).toEqual(["c2"]);
    const [, segment, steer, next] = result.current.messages.map(expectChat);
    expect(segment?.interruption).toBeUndefined();
    expect(segment?.stats).toMatchObject({
      total_tokens: 100,
      duration_ms: 4000,
    });
    expect(steer?.role).toBe("user");
    expect(next?.stats?.total_tokens).toBe(30);

    end({ seq: 6, type: "cancelled" });
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("falls back from steer to the queue and sends leftovers when the run ends", async () => {
    const chatResponse = vi.fn(() =>
      createJsonResponse({
        run: { ...RUN, id: "run-3" },
        session: { id: "session-2", title: "Running" },
        message: acceptedMessage,
      }),
    );
    const { fetchMock, end } = mockRunningSession({
      "/api/runs/run-2/steer": createJsonResponse(
        { detail: { message: "run is not accepting steers" } },
        409,
      ),
      "/api/sessions/session-2/queue": createJsonResponse(
        { detail: { message: "session has no running chat to queue on" } },
        409,
      ),
      "/api/chat": chatResponse,
      "/api/runs/run-3/stream": sseResponse("data: [DONE]\n\n"),
    });
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.loading).toBe(true));

    await act(async () => {
      expect(result.current.steer({ text: "first", workspaceFiles: [] })).toBe(true);
    });
    await waitFor(() => expect(calls(fetchMock, "/api/sessions/session-2/queue")).toHaveLength(1));
    await act(async () => {
      result.current.queue({
        text: "second @a.ts",
        workspaceFiles: [{ path: "a.ts", name: "a.ts", kind: "text" }],
      });
    });
    await waitFor(() => expect(calls(fetchMock, "/api/sessions/session-2/queue")).toHaveLength(2));
    // Both 409s leave the items in the local queue until the stream ends.
    expect(result.current.pending.steers).toEqual([]);
    expect(result.current.pending.queue.map((item) => item.submission.text)).toEqual([
      "first",
      "second @a.ts",
    ]);
    expect(chatResponse).not.toHaveBeenCalled();

    end();

    await waitFor(() => {
      expect(chatResponse).toHaveBeenCalledOnce();
      expect(result.current.loading).toBe(false);
    });
    const body = JSON.parse(String(calls(fetchMock, "/api/chat")[0]?.[1]?.body));
    expect(body.session_id).toBe("session-2");
    expect(body.input).toEqual([
      { type: "text", text: "first" },
      { type: "text", text: "second @a.ts" },
      { type: "text", path: "a.ts", name: "a.ts", is_attachment: true },
    ]);
    expect(result.current.pending).toEqual({ steers: [], queue: [] });
    expect(result.current.sendError).toBeNull();
    const user = expectChat(result.current.messages.at(-2));
    expect(user.content[0]).toMatchObject({ text: "first\n\nsecond @a.ts" });
  });

  it("restores pending input steers first when the run is cancelled", async () => {
    const onRestore = vi.fn();
    const { fetchMock, end } = mockRunningSession(
      {},
      {
        pending: {
          steers: [pendingMessage("use sqlite", "c1")],
          queue: [pendingMessage("then tests", "c2")],
        },
      },
    );
    const { result } = renderChatHook(undefined, undefined, onRestore);
    await waitFor(() => expect(result.current.pending.queue).toHaveLength(1));

    end({ seq: 1, type: "cancelled" });

    await waitFor(() => expect(onRestore).toHaveBeenCalledOnce());
    expect(
      onRestore.mock.calls[0]?.[0].map((item: { id: string; submission: { text: string } }) => [
        item.id,
        item.submission.text,
      ]),
    ).toEqual([
      ["c1", "use sqlite"],
      ["c2", "then tests"],
    ]);
    expect(result.current.pending).toEqual({ steers: [], queue: [] });
    expect(calls(fetchMock, "/api/chat")).toHaveLength(0);
  });

  it("restores a steer on Stop and ignores its late 409", async () => {
    const onRestore = vi.fn();
    let rejectSteer!: () => void;
    const { fetchMock } = mockRunningSession({
      "/api/runs/run-2/steer": () =>
        new Promise<Response>((resolve) => {
          rejectSteer = () =>
            resolve(
              createJsonResponse({ detail: { message: "run is not accepting steers" } }, 409),
            );
        }),
      "/api/runs/run-2/cancel": createJsonResponse({ status: "ok" }),
    });
    const { result } = renderChatHook(undefined, undefined, onRestore);
    await waitFor(() => expect(result.current.loading).toBe(true));

    await act(async () => {
      result.current.steer({ text: "late", workspaceFiles: [] });
    });
    expect(result.current.pending.steers).toHaveLength(1);

    act(() => result.current.cancel());
    expect(result.current.pending.steers).toEqual([]);
    await waitFor(() => expect(onRestore).toHaveBeenCalledOnce());
    expect(onRestore.mock.calls[0]?.[0][0].submission.text).toBe("late");
    await waitFor(() => expect(result.current.loading).toBe(false));

    await act(async () => rejectSteer());
    expect(onRestore).toHaveBeenCalledOnce();
    expect(calls(fetchMock, "/api/sessions/session-2/queue")).toHaveLength(0);
    expect(calls(fetchMock, "/api/chat")).toHaveLength(0);
  });

  it("keeps a steer on Stop that the reloaded history shows delivered", async () => {
    const onRestore = vi.fn();
    let steerId = "";
    mockRunningSession(
      {
        "/api/runs/run-2/steer": createJsonResponse({ run: RUN }),
        "/api/runs/run-2/cancel": createJsonResponse({ status: "ok" }),
      },
      {
        reloaded: () => [
          {
            role: "user",
            content: [{ type: "text", text: "landed" }],
            meta: { steer: true, input_ids: [steerId] },
          },
        ],
      },
    );
    const { result } = renderChatHook(undefined, undefined, onRestore);
    await waitFor(() => expect(result.current.loading).toBe(true));

    await act(async () => {
      result.current.steer({ text: "landed", workspaceFiles: [] });
      result.current.steer({ text: "not yet", workspaceFiles: [] });
    });
    steerId = result.current.pending.steers[0]?.id ?? "";
    expect(steerId).not.toBe("");

    act(() => result.current.cancel());
    await waitFor(() => expect(result.current.loading).toBe(false));
    await waitFor(() => expect(onRestore).toHaveBeenCalledOnce());
    expect(
      onRestore.mock.calls[0]?.[0].map(
        (item: { submission: { text: string } }) => item.submission.text,
      ),
    ).toEqual(["not yet"]);
    expect(result.current.messages.map((message) => expectChat(message).role)).toEqual([
      "user",
      "user",
    ]);
  });

  it("moves a queued item into the current turn with one request", async () => {
    const { fetchMock, end } = mockRunningSession(
      {
        "/api/sessions/session-2/queue/q1/steer": createJsonResponse({
          run: RUN,
        }),
        "/api/sessions/session-2/queue/q2/steer": createJsonResponse(
          { detail: { message: "run is not accepting steers" } },
          409,
        ),
      },
      {
        pending: {
          steers: [],
          queue: [pendingMessage("one", "q1"), pendingMessage("two", "q2")],
        },
      },
    );
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.pending.queue).toHaveLength(2));

    await act(async () => {
      result.current.steerQueued("q1");
      result.current.steerQueued("q2");
    });
    await waitFor(() =>
      expect(result.current.pending.steers.map((item) => item.id)).toEqual(["q1"]),
    );
    expect(result.current.pending.queue.map((item) => item.id)).toEqual(["q2"]);
    expect(calls(fetchMock, "/api/runs/run-2/steer")).toHaveLength(0);
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE")).toHaveLength(0);

    end({ seq: 1, type: "cancelled" });
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("deletes a queued item the server accepted after it was removed", async () => {
    let acceptQueue!: () => void;
    const { fetchMock, end } = mockRunningSession({
      "/api/sessions/session-2/queue": (init) =>
        init?.method === "DELETE"
          ? createJsonResponse({ detail: "queued message not found" }, 404)
          : new Promise<Response>((resolve) => {
              acceptQueue = () => resolve(createJsonResponse({ run: RUN }));
            }),
    });
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.loading).toBe(true));
    await act(async () => {
      result.current.queue({ text: "gone", workspaceFiles: [] });
    });
    const id = result.current.pending.queue[0]?.id ?? "";

    await act(async () => {
      await result.current.removeQueued(id);
    });
    expect(result.current.pending.queue).toEqual([]);
    const deletes = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE");
    expect(deletes()).toHaveLength(1);

    await act(async () => acceptQueue());
    await waitFor(() => expect(deletes()).toHaveLength(2));
    expect(String(deletes()[1]?.[0])).toBe(`/api/sessions/session-2/queue/${id}`);

    end();
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("stays busy until a queue request in flight settles, then sends leftovers", async () => {
    let rejectQueue!: () => void;
    const chatResponse = vi.fn(() =>
      createJsonResponse({
        run: { ...RUN, id: "run-3" },
        session: { id: "session-2", title: "Running" },
        message: acceptedMessage,
      }),
    );
    const { end } = mockRunningSession({
      "/api/sessions/session-2/queue": () =>
        new Promise<Response>((resolve) => {
          rejectQueue = () =>
            resolve(
              createJsonResponse({ detail: { message: "session has no running chat" } }, 409),
            );
        }),
      "/api/chat": chatResponse,
      "/api/runs/run-3/stream": sseResponse("data: [DONE]\n\n"),
    });
    const { result } = renderChatHook();
    await waitFor(() => expect(result.current.loading).toBe(true));
    await act(async () => {
      result.current.queue({ text: "late", workspaceFiles: [] });
    });

    end();
    await act(async () => {
      await Promise.resolve();
    });
    expect(chatResponse).not.toHaveBeenCalled();
    expect(result.current.pending.queue).toHaveLength(1);
    // A send now would race the leftovers' own request.
    expect(result.current.loading).toBe(true);
    let accepted!: boolean;
    await act(async () => {
      accepted = await result.current.send({ text: "manual", workspaceFiles: [] });
    });
    expect(accepted).toBe(false);

    await act(async () => rejectQueue());
    await waitFor(() => expect(chatResponse).toHaveBeenCalledOnce());
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("drops the pending input when the session changes during the reload after Stop", async () => {
    const onRestore = vi.fn();
    let finishReload!: () => void;
    const { session } = mockRunningSession({
      "/api/runs/run-2/steer": createJsonResponse({ run: RUN }),
      "/api/runs/run-2/cancel": createJsonResponse({ status: "ok" }),
      "/api/sessions/session-1": createSessionResponse({
        session: { id: "session-1", title: "Other" },
        messages: [],
      }),
    });
    const { result } = renderChatHook(undefined, undefined, onRestore);
    await waitFor(() => expect(result.current.loading).toBe(true));
    await act(async () => {
      result.current.steer({ text: "late", workspaceFiles: [] });
    });
    session.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishReload = () =>
            resolve(
              createSessionResponse({
                session: { id: "session-2", title: "Running" },
                messages: [],
              }),
            );
        }),
    );

    act(() => result.current.cancel());
    await waitFor(() => expect(session).toHaveBeenCalledTimes(2));
    await act(async () => {
      await result.current.selectSession("session-1");
    });
    await act(async () => finishReload());

    expect(result.current.activeSession.id).toBe("session-1");
    expect(onRestore).not.toHaveBeenCalled();
  });
});

describe("useChat server events", () => {
  class FakeEventSource {
    static instances: FakeEventSource[] = [];
    onopen: ((event: Event) => void) | null = null;
    onmessage: ((event: MessageEvent<string>) => void) | null = null;
    onerror: ((event: Event) => void) | null = null;
    close = vi.fn();
    constructor(readonly url: string) {
      FakeEventSource.instances.push(this);
    }
    emit(event: unknown) {
      act(() => {
        this.onmessage?.({ data: JSON.stringify(event) } as MessageEvent);
      });
    }
  }

  const runInfo = (id: string, last_seq = 0) => ({
    id,
    session_id: "session-1",
    kind: "chat" as const,
    status: "running",
    last_seq,
  });
  const jobInfo = (id: string, label = "sleep 30") => ({
    id,
    tool_use_id: `call-${id}`,
    name: "bash" as const,
    label,
    pid: 7,
    started_at: "2026-01-01T00:00:00+00:00",
  });
  const idleSession = {
    session: { id: "session-1", title: "Saved" },
    messages: [
      { role: "user", content: [{ type: "text", text: "hi" }] },
      { role: "assistant", content: [{ type: "text", text: "hello" }] },
    ],
  };

  const calls = (fetchMock: ReturnType<typeof mockFetch>, url: string) =>
    fetchMock.mock.calls.filter(([callUrl]) => String(callUrl) === url).length;
  const SESSION_URL = "/api/sessions/session-1";
  const LIST_URL = "/api/sessions?cwd=%2Fworkspace%2Fa";

  /** Render the hook on saved `session-1`; `session` answers each GET of it. */
  async function renderWithSession(
    session: () => Response,
    routes: Record<string, MockResponse> = {},
  ) {
    saveActiveSession("/workspace/a", "session-1");
    const fetchMock = mockFetch({
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-1", title: "Saved" }],
      }),
      [SESSION_URL]: () => session(),
      ...routes,
    });
    const hook = renderChatHook();
    await waitFor(() => {
      expect(hook.result.current.messages.length).toBeGreaterThan(0);
      expect(calls(fetchMock, SESSION_URL)).toBe(1);
    });
    const source = FakeEventSource.instances.at(-1);
    if (!source) throw new Error("no EventSource opened");
    return { ...hook, fetchMock, source };
  }

  beforeEach(() => {
    FakeEventSource.instances = [];
    vi.stubGlobal("EventSource", FakeEventSource);
  });

  it("opens /api/events on mount and closes it on unmount", async () => {
    const { source, unmount } = await renderWithSession(() => createSessionResponse(idleSession));

    expect(source.url).toBe("/api/events");
    expect(source.close).not.toHaveBeenCalled();
    unmount();
    expect(source.close).toHaveBeenCalledTimes(1);
  });

  it("reloads an idle session when a run starts there and shows its job marker", async () => {
    const wake = {
      ...idleSession,
      messages: [
        ...idleSession.messages,
        {
          role: "user",
          content: [
            {
              type: "text",
              text: "Background bash finished (pid 3, exit code 0): sleep 1\nLog: /tmp/a.log\n\ndone",
              meta: {
                job: {
                  id: "job-1",
                  tool_use_id: "call-1",
                  name: "bash",
                  label: "sleep 1",
                  exit_code: 0,
                },
              },
            },
          ],
        },
      ],
      active_run: runInfo("run-bg", 2),
    };
    const session = vi
      .fn()
      .mockReturnValueOnce(createSessionResponse(idleSession))
      .mockReturnValue(createSessionResponse(wake));
    const live = openStream();
    const { result, fetchMock, source } = await renderWithSession(session, {
      "/api/runs/run-bg/stream": live.response,
    });
    const listCalls = calls(fetchMock, LIST_URL);

    source.emit({
      type: "run_started",
      session_id: "session-1",
      run: runInfo("run-bg"),
    });

    await waitFor(() => {
      expect(result.current.loading).toBe(true);
      expect(calls(fetchMock, "/api/runs/run-bg/stream?after=2")).toBe(1);
    });
    expect(calls(fetchMock, SESSION_URL)).toBe(2);
    expect(calls(fetchMock, LIST_URL)).toBeGreaterThan(listCalls);
    expect(result.current.messages.at(-1)).toMatchObject({
      kind: "job-marker",
      jobs: [{ label: "sleep 1", exit_code: 0, output: "done" }],
    });

    live.end();
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("defers the reload until this client's stream ends", async () => {
    const session = vi
      .fn()
      .mockReturnValueOnce(createSessionResponse({ ...idleSession, active_run: runInfo("run-1") }))
      .mockReturnValue(createSessionResponse(idleSession));
    const live = openStream();
    const { result, fetchMock, source } = await renderWithSession(session, {
      "/api/runs/run-1/stream": live.response,
    });
    await waitFor(() => expect(result.current.loading).toBe(true));

    source.emit({
      type: "run_started",
      session_id: "session-1",
      run: runInfo("run-2"),
    });
    await act(async () => {});
    expect(calls(fetchMock, SESSION_URL)).toBe(1);

    live.end();
    await waitFor(() => expect(calls(fetchMock, SESSION_URL)).toBe(2));
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("follows a new run after a dropped stream recovers to an idle session", async () => {
    const session = vi
      .fn()
      .mockReturnValueOnce(
        createSessionResponse({
          ...idleSession,
          messages: idleSession.messages.slice(0, 1),
          active_run: runInfo("run-1"),
        }),
      )
      .mockReturnValueOnce(createSessionResponse(idleSession))
      .mockReturnValueOnce(
        createSessionResponse({
          ...idleSession,
          messages: [
            ...idleSession.messages,
            { role: "user", content: [{ type: "text", text: "hi again" }] },
          ],
          active_run: runInfo("run-2"),
        }),
      );
    const first = openStream();
    const { result, source } = await renderWithSession(session, {
      "/api/runs/run-1/stream": first.response,
      "/api/runs/run-2/stream?after=0": sseResponse(
        'data: {"type":"text","delta":"reply from the new run","seq":1}\n\ndata: [DONE]\n\n',
      ),
    });
    await waitFor(() => expect(result.current.loading).toBe(true));

    first.drop();
    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.messages.at(-1)).toMatchObject({
        role: "assistant",
        content: [{ type: "text", text: "hello" }],
      });
    });

    source.emit({ type: "run_started", session_id: "session-1", run: runInfo("run-2") });
    await waitFor(() =>
      expect(result.current.messages.at(-1)).toMatchObject({
        role: "assistant",
        content: [{ type: "text", text: "reply from the new run" }],
      }),
    );
  });

  it("reloads for a run announced during a send that then fails", async () => {
    let rejectPost!: () => void;
    const posted = new Promise<void>((resolve) => {
      rejectPost = resolve;
    });
    const { result, fetchMock, source } = await renderWithSession(
      () => createSessionResponse(idleSession),
      {
        "/api/chat": async () => {
          await posted;
          return createJsonResponse({ detail: "provider unavailable" }, 500);
        },
      },
    );

    let sent!: Promise<boolean>;
    act(() => {
      sent = result.current.send({ text: "go", workspaceFiles: [] });
    });
    source.emit({ type: "run_started", session_id: "session-1", run: runInfo("run-bg") });
    await act(async () => {});
    expect(calls(fetchMock, SESSION_URL)).toBe(1);

    rejectPost();
    await expect(sent).resolves.toBe(false);
    await waitFor(() => expect(calls(fetchMock, SESSION_URL)).toBe(2));
  });

  it("does not reload for the run its own send is starting", async () => {
    let resolvePost!: () => void;
    const posted = new Promise<void>((resolve) => {
      resolvePost = resolve;
    });
    const { result, fetchMock, source } = await renderWithSession(
      () => createSessionResponse(idleSession),
      {
        "/api/chat": async () => {
          await posted;
          return createJsonResponse({
            run: runInfo("run-new"),
            session: { id: "session-1", title: "Saved" },
            message: acceptedMessage,
          });
        },
        "/api/runs/run-new/stream": sseResponse("data: [DONE]\n\n"),
      },
    );

    let sent!: Promise<boolean>;
    act(() => {
      sent = result.current.send({ text: "go", workspaceFiles: [] });
    });
    source.emit({
      type: "run_started",
      session_id: "session-1",
      run: runInfo("run-new"),
    });
    resolvePost();
    await act(async () => {
      await sent;
    });

    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => {});
    expect(calls(fetchMock, "/api/runs/run-new/stream?after=0")).toBe(1);
    expect(calls(fetchMock, SESSION_URL)).toBe(1);
  });

  it("leaves a newer compact request in charge when an abandoned one answers", async () => {
    const responders: Array<(response: Response) => void> = [];
    const { result, fetchMock, source } = await renderWithSession(
      () => createSessionResponse(idleSession),
      {
        [`${SESSION_URL}/compact`]: () =>
          new Promise<Response>((resolve) => {
            responders.push(resolve);
          }),
      },
    );

    act(() => {
      void result.current.compactSession();
    });
    // Leave and come back: the first request is abandoned, not cancelled.
    act(() => result.current.createSession());
    await act(async () => {
      await result.current.selectSession("session-1");
    });
    act(() => {
      void result.current.compactSession();
    });
    expect(responders).toHaveLength(2);

    await act(async () =>
      responders[0]?.(createJsonResponse({ detail: "nothing to compact" }, 400)),
    );
    expect(result.current.runKind).toBe("compact");
    expect(result.current.compactError).toBeNull();

    // The newer request is still in flight, so a run started elsewhere waits.
    const loads = calls(fetchMock, SESSION_URL);
    source.emit({
      type: "run_started",
      session_id: "session-1",
      run: runInfo("run-other"),
    });
    await act(async () => {});
    expect(calls(fetchMock, SESSION_URL)).toBe(loads);
  });

  it("keeps the shown session's running jobs from the snapshot and job events", async () => {
    const { result, source } = await renderWithSession(() =>
      createSessionResponse({ ...idleSession, jobs: [jobInfo("job-1")] }),
    );
    expect(result.current.jobs).toEqual([jobInfo("job-1")]);

    source.emit({
      type: "job_started",
      session_id: "session-1",
      job: jobInfo("job-2", "make"),
    });
    source.emit({
      type: "job_started",
      session_id: "session-other",
      job: jobInfo("job-3"),
    });
    expect(result.current.jobs).toEqual([jobInfo("job-1"), jobInfo("job-2", "make")]);

    source.emit({
      type: "job_finished",
      session_id: "session-other",
      job: jobInfo("job-2", "make"),
    });
    source.emit({
      type: "job_finished",
      session_id: "session-1",
      job: jobInfo("job-1"),
    });
    expect(result.current.jobs).toEqual([jobInfo("job-2", "make")]);
  });

  it("stops a job with DELETE, ignoring 404 and reporting other failures", async () => {
    const { result, fetchMock } = await renderWithSession(
      () => createSessionResponse({ ...idleSession, jobs: [jobInfo("job-1"), jobInfo("job-2")] }),
      {
        [`${SESSION_URL}/jobs/job-1`]: createJsonResponse(
          { detail: "background job not found" },
          404,
        ),
        [`${SESSION_URL}/jobs/job-2`]: createJsonResponse({ detail: "boom" }, 500),
      },
    );

    await act(async () => {
      await result.current.stopJob("job-1");
    });
    expect(result.current.sendError).toBeNull();

    await act(async () => {
      await result.current.stopJob("job-2");
    });
    expect(result.current.sendError).toBe("Failed to stop background job (500)");
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE")).toEqual([
      [`${SESSION_URL}/jobs/job-1`, { method: "DELETE" }],
      [`${SESSION_URL}/jobs/job-2`, { method: "DELETE" }],
    ]);
  });

  it("shows the results the server attached to the sent message", async () => {
    const live = openStream();
    const { result } = await renderWithSession(() => createSessionResponse(idleSession), {
      "/api/chat": createJsonResponse({
        run: runInfo("run-2"),
        session: { id: "session-1", title: "Saved" },
        message: {
          role: "user",
          content: [
            {
              type: "text",
              text: "Background bash finished (pid 3, exit code 0): sleep 1\nLog: /tmp/a.log\n\ndone",
              meta: {
                job: {
                  id: "job-1",
                  tool_use_id: "call-1",
                  name: "bash",
                  label: "sleep 1",
                  exit_code: 0,
                },
              },
            },
            { type: "text", text: "what happened?" },
          ],
        },
      }),
      "/api/runs/run-2/stream?after=0": live.response,
    });

    await act(async () => {
      await result.current.send({ text: "what happened?", workspaceFiles: [] });
    });

    expect(result.current.messages.slice(2, 4)).toMatchObject([
      { kind: "job-marker", jobs: [{ label: "sleep 1", exit_code: 0 }] },
      { role: "user", content: [{ type: "text", text: "what happened?" }] },
    ]);

    live.end();
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it("drops the running jobs with the session when the workspace changes", async () => {
    saveActiveSession("/workspace/a", "session-1");
    mockFetch({
      "/api/sessions?cwd=%2Fworkspace%2Fb": createJsonResponse({
        sessions: [],
      }),
      "/api/sessions?cwd=": createJsonResponse({
        sessions: [{ id: "session-1", title: "Saved" }],
      }),
      [SESSION_URL]: createSessionResponse({
        ...idleSession,
        jobs: [jobInfo("job-1")],
      }),
    });
    const hook = renderHook(
      (cwd: string) => useChat({ provider: "", model: "", cwd, reasoningEfforts: {} }),
      { initialProps: "/workspace/a" },
    );
    await waitFor(() => expect(hook.result.current.jobs).toEqual([jobInfo("job-1")]));

    hook.rerender("/workspace/b");

    await waitFor(() => expect(hook.result.current.activeSession.isDraft).toBe(true));
    expect(hook.result.current.jobs).toEqual([]);
  });

  it("keeps one subscription across a workspace change", async () => {
    const LIST_B = "/api/sessions?cwd=%2Fworkspace%2Fb";
    const fetchMock = mockFetch({
      [LIST_B]: createJsonResponse({ sessions: [] }),
      "/api/sessions?cwd=": createJsonResponse({ sessions: [] }),
    });
    const hook = renderHook(
      (cwd: string) => useChat({ provider: "", model: "", cwd, reasoningEfforts: {} }),
      { initialProps: "/workspace/a" },
    );
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(1));
    hook.rerender("/workspace/b");
    await waitFor(() => expect(calls(fetchMock, LIST_B)).toBe(1));

    expect(FakeEventSource.instances).toHaveLength(1);
    const source = FakeEventSource.instances[0];
    expect(source?.close).not.toHaveBeenCalled();
    // Events still refresh the list of the workspace now shown.
    source?.emit({ type: "run_started", session_id: "other", run: runInfo("run-x") });
    await waitFor(() => expect(calls(fetchMock, LIST_B)).toBe(2));
  });

  it("leaves agent runs to the transcript dialog", async () => {
    const { fetchMock, source } = await renderWithSession(() => createSessionResponse(idleSession));
    const listCalls = calls(fetchMock, LIST_URL);

    for (const type of ["run_started", "run_finished"]) {
      source.emit({
        type,
        session_id: "session-1/call-a",
        run: { ...runInfo("run-a"), session_id: "session-1/call-a", kind: "agent" },
      });
    }
    await act(async () => {});

    expect(calls(fetchMock, LIST_URL)).toBe(listCalls);
    expect(calls(fetchMock, SESSION_URL)).toBe(1);
  });

  it("only refreshes the list for another session and never syncs a draft", async () => {
    const { result, fetchMock, source } = await renderWithSession(() =>
      createSessionResponse(idleSession),
    );
    const listCalls = calls(fetchMock, LIST_URL);

    source.emit({
      type: "run_started",
      session_id: "session-other",
      run: { ...runInfo("run-x"), session_id: "session-other" },
    });
    await waitFor(() => expect(calls(fetchMock, LIST_URL)).toBeGreaterThan(listCalls));
    expect(calls(fetchMock, SESSION_URL)).toBe(1);

    act(() => {
      result.current.createSession();
    });
    await waitFor(() => expect(result.current.activeSession.isDraft).toBe(true));
    const draftId = result.current.activeSession.id;
    source.emit({
      type: "run_started",
      session_id: draftId,
      run: { ...runInfo("run-y"), session_id: draftId },
    });
    act(() => {
      source.onopen?.(new Event("open"));
      source.onopen?.(new Event("open"));
    });
    await act(async () => {});
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).startsWith("/api/sessions/")),
    ).toHaveLength(1);
  });
});
