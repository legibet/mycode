import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { type SessionLinks, SessionLinksContext } from "@/components/messages/sessionLinks";
import { ToolCard } from "@/components/messages/ToolCard";

function withLinks(ui: ReactNode, links: SessionLinks) {
  return <SessionLinksContext value={links}>{ui}</SessionLinksContext>;
}

function fakeLinks() {
  return { openAgent: vi.fn(), logUrl: (id: string) => `/api/sessions/s1/logs/${id}` };
}

describe("ToolCard background bash", () => {
  const STARTED =
    "Started in background (pid 1): make\nLog: /tmp/mycode/tool-output/bash-call-1.log";
  const bash = (metadata?: Record<string, unknown>) => (
    <ToolCard
      id="call-1"
      name="bash"
      args={{ command: "make all", background: true }}
      finalOutput={STARTED}
      metadata={metadata}
    />
  );

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows a background command's job status in the collapsed row", () => {
    const { rerender } = render(bash({ background: true }));
    expect(screen.getByText("background")).toBeInTheDocument();

    rerender(bash({ background: true, running: true }));
    expect(screen.getByText("background · running")).toBeInTheDocument();

    rerender(bash({ background: true, exit_code: 0 }));
    expect(screen.getByText("background · exit 0")).toBeInTheDocument();

    rerender(bash({ background: true, exit_code: 2 }));
    expect(screen.getByText("background · exit 2")).toBeInTheDocument();

    rerender(bash());
    expect(screen.queryByText("background")).not.toBeInTheDocument();
  });

  it("opens to the command and the job's output once it has finished, not the start notice", async () => {
    const user = userEvent.setup();
    render(
      withLinks(
        bash({ background: true, pid: 1, exit_code: 2, job_output: "make: *** [all] Error 2" }),
        fakeLinks(),
      ),
    );

    const row = screen.getByRole("button", { expanded: false });
    await user.click(row);

    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("make: *** [all] Error 2")).toBeInTheDocument();
    expect(screen.getAllByText("make all").some((node) => !row.contains(node))).toBe(true);
    expect(screen.queryByText(/Started in background/)).toBeNull();
  });

  it("streams a running command's log only while open, resuming after the bytes read", async () => {
    vi.useFakeTimers();
    const advanceTimers = vi.advanceTimersByTime.bind(vi);
    // RTL's asyncWrapper checks globalThis.jest to drain its 0ms timer under fake timers.
    vi.stubGlobal("jest", { advanceTimersByTime: advanceTimers });
    const user = userEvent.setup({ advanceTimers });
    const encoder = new TextEncoder();
    // One "é" split across the two connections still decodes.
    const bytes = encoder.encode("collected 3 items\né");
    let pulls = 0;
    const first = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (pulls++ === 0) controller.enqueue(bytes.slice(0, -1));
        else controller.error(new TypeError("network"));
      },
    });
    const url = "/api/sessions/s1/logs/job-1";
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const requested = String(input);
      if (requested === `${url}?after=0`) return new Response(first);
      if (requested === `${url}?after=${bytes.length - 1}`) {
        return new Response(new Uint8Array([...bytes.slice(-1), ...encoder.encode(" done\n")]));
      }
      throw new Error(`Unexpected fetch: ${requested}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(
      withLinks(bash({ background: true, pid: 1, job_id: "job-1", running: true }), fakeLinks()),
    );

    expect(fetchMock).not.toHaveBeenCalled();
    const row = screen.getByRole("button", { expanded: false });
    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");

    await act(() => vi.advanceTimersByTimeAsync(1_000));

    expect(screen.getByText("collected 3 items é done")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(/Started in background/)).toBeNull();
  });

  it("clears a missing log notice and streams output when reopened", async () => {
    const user = userEvent.setup();
    let resolveSecond!: (response: Response) => void;
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 404 }))
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveSecond = resolve;
          }),
      );
    vi.stubGlobal("fetch", fetchMock);
    render(
      withLinks(bash({ background: true, pid: 1, job_id: "job-1", running: true }), fakeLinks()),
    );

    const row = screen.getByRole("button", { expanded: false });
    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByText("No log for this command.")).toBeInTheDocument();

    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "false");
    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");

    expect(screen.getByText("Waiting for output…")).toBeInTheDocument();
    expect(screen.queryByText("No log for this command.")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    resolveSecond(new Response("output ready\n"));
    expect(await screen.findByText("output ready")).toBeInTheDocument();
  });
});

describe("ToolCard agent", () => {
  const agent = (props: Partial<Parameters<typeof ToolCard>[0]>) => (
    <ToolCard
      id="call-a"
      name="agent"
      args={{ description: "Map the config", prompt: "Find where config loads" }}
      {...props}
    />
  );

  it("shows the latest three progress lines while a blocking call runs", async () => {
    const user = userEvent.setup();
    render(agent({ pending: true, output: "Read a.py\nRead b.py\nBash rg config\nEdit c.py\n" }));

    const row = screen.getByRole("button", { name: /Map the config/ });
    expect(within(row).getByText("running")).toBeInTheDocument();

    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(screen.queryByText("Read a.py")).toBeNull();
    expect(screen.getByText("Read b.py")).toBeInTheDocument();
    expect(screen.getByText("Bash rg config")).toBeInTheDocument();
    expect(screen.getByText("Edit c.py")).toBeInTheDocument();
  });

  it("renders the final reply as markdown without the notice, with the call's stats", async () => {
    const user = userEvent.setup();
    render(
      agent({
        finalOutput:
          'Config loads from **two** files.\n\n[Agent call-a finished. Continue it with resume="call-a".]',
        metadata: {
          session_id: "call-a",
          background: false,
          status: "completed",
          tool_calls: 12,
          duration_ms: 45210,
          cost: { total: 0.03 },
        },
      }),
    );

    const row = screen.getByRole("button", { name: /Map the config/ });
    expect(within(row).getByText("12 tools · 45s · $0.03")).toBeInTheDocument();

    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("two").tagName).toBe("STRONG");
    expect(screen.queryByText(/Continue it with resume/)).toBeNull();
  });

  it("marks a failed call and keeps its error text", async () => {
    const user = userEvent.setup();
    render(
      agent({
        finalOutput: "partial\nerror: max_turns reached",
        isError: true,
        metadata: {
          session_id: "call-a",
          background: false,
          status: "failed",
          tool_calls: 3,
          duration_ms: 1000,
        },
      }),
    );

    const row = screen.getByRole("button", { name: /Map the config/ });
    expect(within(row).getByText("failed · 3 tools · 1s")).toBeInTheDocument();

    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(/error: max_turns reached/)).toBeInTheDocument();
  });

  it("opens a background start only once its job has replied, and follows the job in the pill", async () => {
    const user = userEvent.setup();
    const start = { session_id: "call-a", background: true };
    const card = (metadata: Record<string, unknown>) =>
      agent({ finalOutput: "Started agent in background: Map the config", metadata });
    const { rerender } = render(card(start));
    expect(screen.getByText("background")).toBeInTheDocument();

    rerender(card({ ...start, running: true }));
    expect(screen.getByText("background · running")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Map the config/ })).toBeNull();

    rerender(
      card({
        ...start,
        status: "cancelled",
        tool_calls: 2,
        duration_ms: 4000,
        cost: { total: 0.01 },
        job_output: "Config loads from **two** files.",
      }),
    );
    expect(screen.getByText("stopped · 2 tools · 4s · $0.01")).toBeInTheDocument();
    const row = screen.getByRole("button", { name: /Map the config/ });
    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("two").tagName).toBe("STRONG");
    expect(screen.queryByText(/Started agent in background/)).toBeNull();
  });

  it("toggles its body on a row click and opens the child its call names", async () => {
    const user = userEvent.setup();
    const links = fakeLinks();
    // No transcript to open until the call names its child.
    const { rerender } = render(withLinks(agent({ pending: true, output: "" }), links));
    expect(screen.queryByRole("button", { name: "Open transcript" })).toBeNull();

    const named = { session_id: "child-a", background: false };
    rerender(withLinks(agent({ pending: true, output: "Read a.py\n", metadata: named }), links));
    const row = screen.getByRole("button", { name: /Map the config/ });
    expect(row).toHaveAttribute("aria-expanded", "false");
    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(links.openAgent).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Open transcript" }));
    expect(links.openAgent).toHaveBeenCalledExactlyOnceWith("child-a");

    // A resumed call opens the child named by the server, not the resume argument.
    rerender(
      withLinks(
        agent({
          id: "call-b",
          args: { description: "Go on", prompt: "…", resume: "requested-child" },
          metadata: { session_id: "resumed-child", background: false },
        }),
        links,
      ),
    );
    await user.click(screen.getByRole("button", { name: "Open transcript" }));
    expect(links.openAgent.mock.calls).toEqual([["child-a"], ["resumed-child"]]);
  });
});

describe("ToolCard python", () => {
  const args = {
    description: "Fix the typo",
    code: "await edit(path='a.py', edits=edits)\nprint('done')",
  };
  const child = (id: string, name: string, input: Record<string, unknown>, pending = false) => ({
    type: "tool_use" as const,
    id,
    name,
    input,
    renderKey: id,
    runtime: {
      pending,
      output: "",
      finalOutput: pending ? null : "ok",
      metadata: null,
      isError: false,
    },
  });
  const calls = [
    child("py/1", "read", { path: "a.py" }),
    child("py/2", "read", { path: "b.py" }),
    child("py/3", "read", { path: "c.py" }),
    child("py/4", "bash", { command: "make" }, true),
  ];

  it("titles the row with its description and opens to code, calls and output", async () => {
    const user = userEvent.setup();
    const { container } = render(
      <ToolCard
        id="py"
        name="python"
        args={args}
        finalOutput="done"
        calls={calls.slice(0, 3)}
        omittedCalls={2}
      />,
    );

    const row = screen.getByRole("button", { name: /Fix the typo/ });
    expect(screen.queryByText("python")).not.toBeInTheDocument();
    expect(within(row).getByText("5 calls")).toBeInTheDocument();

    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");

    // Highlighting splits the code into tokens.
    expect(container).toHaveTextContent("print('done')");

    expect(screen.getByRole("button", { name: /read.*a\.py/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /read.*b\.py/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /read.*c\.py/ })).toBeInTheDocument();
    expect(screen.getByText("2 more calls not listed")).toBeInTheDocument();
    expect(screen.getByText("done")).toBeInTheDocument();
  });

  it("opens to its latest calls and live output while it runs", async () => {
    const user = userEvent.setup();
    const { container } = render(
      <ToolCard id="py" name="python" args={args} output="halfway" pending calls={calls} />,
    );

    const row = screen.getByRole("button", { name: /Fix the typo/ });
    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");

    expect(screen.queryByRole("button", { name: /a\.py/ })).toBeNull();
    expect(screen.getByRole("button", { name: /read.*b\.py/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /read.*c\.py/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /bash.*make/ })).toBeInTheDocument();
    expect(screen.getByText("halfway")).toBeInTheDocument();
    expect(container).not.toHaveTextContent("print('done')");
  });

  it("shows an edit call's diff", async () => {
    const user = userEvent.setup();
    const edit = {
      ...child("py/1", "edit", { path: "a.py" }),
      runtime: {
        pending: false,
        output: "",
        finalOutput: "ok",
        metadata: {
          patch: "@@ -1 +1 @@\n-old_line\n+new_line\n",
          added_lines: 1,
          removed_lines: 1,
        },
        isError: false,
      },
    };
    render(<ToolCard id="py" name="python" args={args} finalOutput="done" calls={[edit]} />);

    const row = screen.getByRole("button", { name: /Fix the typo/ });
    await user.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");

    const editRow = screen.getByRole("button", { name: /a\.py/ });
    await user.click(editRow);
    expect(editRow).toHaveAttribute("aria-expanded", "true");

    expect(within(editRow).getByText("+1")).toBeInTheDocument();
    expect(await screen.findByText(/new_line/)).toBeInTheDocument();
  });
});

describe("ToolCard tool rows", () => {
  it.each([
    {
      name: "search_tools",
      args: { query: "issue", module: "mcp_github" },
      label: "search_tools",
      preview: "mcp_github: issue",
    },
    {
      name: "mcp__github__list_issues",
      args: { repo: "a/b" },
      label: "github: list_issues",
      preview: "a/b",
    },
  ])("shows the formatted label and preview for $name", ({ name, args, label, preview }) => {
    render(<ToolCard id="call-1" name={name} args={args} />);

    const row = screen.getByRole("button");
    expect(within(row).getByText(label)).toBeInTheDocument();
    expect(within(row).getByText(preview)).toBeInTheDocument();
  });
});
