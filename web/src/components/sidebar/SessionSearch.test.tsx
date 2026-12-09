import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SessionSearchHit } from "@/api";
import { SessionSearch } from "@/components/sidebar/SessionSearch";

function hit(
  id: string,
  title: string,
  snippet: SessionSearchHit["snippet"] = null,
): SessionSearchHit {
  return {
    session: { id, title, updated_at: "2026-09-20T10:00:00Z" },
    snippet,
  };
}

function jsonResponse(results: SessionSearchHit[]): Response {
  return new Response(JSON.stringify({ results }), {
    headers: { "Content-Type": "application/json" },
  });
}

function renderSearch() {
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime.bind(vi) });
  const onSelect = vi.fn();
  const onClose = vi.fn();
  render(
    <SessionSearch
      open
      onClose={onClose}
      cwd="/work/my app"
      activeSessionId={undefined}
      onSelect={onSelect}
    />,
  );
  return { user, onSelect, onClose, input: screen.getByRole("combobox") };
}

async function flushDebounce() {
  await act(() => vi.advanceTimersByTimeAsync(250));
}

describe("SessionSearch", () => {
  let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>;

  beforeEach(() => {
    vi.useFakeTimers();
    // RTL's asyncWrapper checks globalThis.jest to drain its 0ms timer under fake timers.
    vi.stubGlobal("jest", { advanceTimersByTime: vi.advanceTimersByTime.bind(vi) });
    fetchMock = vi.fn<typeof fetch>();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("does not fetch for a whitespace-only query", async () => {
    const { user, input } = renderSearch();
    await user.type(input, "   ");
    expect(input).toHaveValue("   ");
    await act(() => vi.advanceTimersByTimeAsync(500));

    expect(screen.getByText("Type to search titles and messages")).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches with encoded q and cwd after the debounce and highlights the match", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        hit("s1", "Fix login", {
          before: "we should ",
          match: "Retry",
          after: " the request",
        }),
      ]),
    );
    const { user, input } = renderSearch();
    await user.type(input, "retry & more");
    await flushDebounce();

    const option = screen.getByRole("option", { name: /Fix login/ });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const url = new URL(String(fetchMock.mock.calls[0]?.[0]), "http://x");
    expect(url.pathname).toBe("/api/sessions/search");
    expect(url.searchParams.get("q")).toBe("retry & more");
    expect(url.searchParams.get("cwd")).toBe("/work/my app");

    const match = within(option).getByText("Retry");
    expect(match.tagName).toBe("MARK");
    expect(option).toHaveTextContent("we should Retry the request");
  });

  it("keeps the match visible by trimming long leading context", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse([
        hit("s1", "Long", {
          before: `${"x".repeat(60)}tail `,
          match: "needle",
          after: "",
        }),
      ]),
    );
    const { user, input } = renderSearch();
    await user.type(input, "needle");
    await flushDebounce();

    const option = screen.getByRole("option", { name: /Long/ });
    const match = within(option).getByText("needle");
    expect(match.tagName).toBe("MARK");
    const snippet = option.textContent?.match(/…x+tail needle/)?.[0];
    expect(snippet).toBeDefined();
    expect(snippet!.length).toBeLessThan("x".repeat(60).length);
  });

  it("selecting a result calls onSelect and onClose", async () => {
    fetchMock.mockResolvedValue(jsonResponse([hit("s42", "Pick me")]));
    const { user, input, onSelect, onClose } = renderSearch();
    await user.type(input, "pick");
    await flushDebounce();

    await user.click(screen.getByRole("option", { name: /Pick me/ }));
    expect(onSelect).toHaveBeenCalledWith("s42");
    expect(onClose).toHaveBeenCalled();
  });

  it("shows the empty message only after a query finishes with no results", async () => {
    fetchMock.mockResolvedValue(jsonResponse([]));
    const { user, input } = renderSearch();
    expect(screen.queryByText("No matching chats")).not.toBeInTheDocument();

    await user.type(input, "nothing");
    await flushDebounce();
    expect(screen.getByText("No matching chats")).toBeInTheDocument();
  });

  it("ignores a stale response for an older query", async () => {
    const old = Promise.withResolvers<Response>();
    const newer = Promise.withResolvers<Response>();
    fetchMock.mockReturnValueOnce(old.promise).mockReturnValueOnce(newer.promise);
    const { user, input } = renderSearch();

    await user.type(input, "old");
    await flushDebounce();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await user.type(input, "er");
    await flushDebounce();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await act(async () => {
      newer.resolve(jsonResponse([hit("new", "Newer result")]));
    });
    expect(screen.getByText("Newer result")).toBeInTheDocument();
    await act(async () => {
      old.resolve(jsonResponse([hit("old", "Stale result")]));
    });
    expect(screen.queryByText("Stale result")).not.toBeInTheDocument();
    expect(screen.getByText("Newer result")).toBeInTheDocument();
  });

  it("selects the first result after the list is replaced", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse([hit("a", "Alpha"), hit("b", "Beta")]))
      .mockResolvedValueOnce(jsonResponse([hit("c", "Gamma")]));
    const { user, input, onSelect } = renderSearch();

    await user.type(input, "ab");
    await flushDebounce();
    await user.keyboard("{ArrowDown}");
    expect(screen.getByRole("option", { name: /Beta/ })).toHaveAttribute("aria-selected", "true");

    await user.type(input, "c");
    await flushDebounce();
    const gamma = screen.getByRole("option", { name: /Gamma/ });
    expect(gamma).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledWith("c");
  });

  it("dims earlier results and blocks Enter while the next query loads", async () => {
    let release: (() => void) | undefined;
    fetchMock.mockResolvedValueOnce(jsonResponse([hit("a", "Alpha")])).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          release = () => resolve(jsonResponse([hit("b", "Beta")]));
        }),
    );
    const { user, input, onSelect } = renderSearch();

    await user.type(input, "a");
    await flushDebounce();
    expect(screen.getByRole("option", { name: /Alpha/ })).toBeInTheDocument();

    await user.type(input, "b");
    await flushDebounce();
    expect(fetchMock).toHaveBeenCalledTimes(2);

    const alpha = screen.getByRole("option", { name: /Alpha/ });
    expect(alpha).toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Enter}");
    expect(onSelect).not.toHaveBeenCalled();

    await act(async () => {
      release?.();
    });
    const beta = screen.getByRole("option", { name: /Beta/ });
    expect(beta).not.toHaveAttribute("aria-disabled", "true");
    await user.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledWith("b");
  });

  it("shows a quiet error when the request fails", async () => {
    fetchMock.mockResolvedValue(new Response("boom", { status: 500 }));
    const { user, input } = renderSearch();
    await user.type(input, "x");
    await flushDebounce();
    expect(screen.getByText("Search failed")).toBeInTheDocument();
  });
});
