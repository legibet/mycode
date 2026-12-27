import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { PermissionPrompt } from "@/components/composer/PermissionPrompt";

const REQUEST = { request_id: "req-1", tool_use_id: "call-1", tool_name: "bash", preview: "ls" };

describe("PermissionPrompt", () => {
  it("preserves focus on another element when mounted and uses a polite live region", () => {
    const onDecide = vi.fn();
    const { rerender } = render(
      <div>
        {null}
        <input aria-label="Message input" />
      </div>,
    );

    const input = screen.getByRole("textbox", { name: "Message input" });
    input.focus();
    expect(document.activeElement).toBe(input);

    rerender(
      <div>
        <PermissionPrompt request={REQUEST} onDecide={onDecide} />
        <input aria-label="Message input" />
      </div>,
    );

    expect(document.activeElement).toBe(input);
    const region = screen.getByRole("region", { name: "Tool permission request" });
    expect(region).toHaveAttribute("aria-live", "polite");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("does not approve on Enter when the container is focused, and denies on Escape inside the prompt", async () => {
    const user = userEvent.setup();
    const onDecide = vi.fn();
    render(<PermissionPrompt request={REQUEST} onDecide={onDecide} />);

    const region = screen.getByRole("region", { name: "Tool permission request" });
    region.focus();
    await user.keyboard("{Enter}");
    expect(onDecide).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    expect(onDecide).toHaveBeenCalledExactlyOnceWith("deny");
  });

  it("invokes the matching decision once when Enter activates the focused button", async () => {
    const user = userEvent.setup();
    const onDecide = vi.fn();
    render(<PermissionPrompt request={REQUEST} onDecide={onDecide} />);

    screen.getByRole("button", { name: "Allow" }).focus();
    await user.keyboard("{Enter}");
    expect(onDecide).toHaveBeenCalledExactlyOnceWith("allow");

    onDecide.mockClear();
    screen.getByRole("button", { name: "Deny & stop" }).focus();
    await user.keyboard("{Enter}");
    expect(onDecide).toHaveBeenCalledExactlyOnceWith("deny");
  });

  it("shows the stop-turn warning and queue counter when multiple requests are queued", () => {
    const { rerender } = render(
      <PermissionPrompt request={REQUEST} permissionCount={1} onDecide={vi.fn()} />,
    );

    expect(
      screen.getByText("Denying stops the current turn and cancels pending requests."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/1 of/)).not.toBeInTheDocument();

    rerender(<PermissionPrompt request={REQUEST} permissionCount={3} onDecide={vi.fn()} />);
    expect(screen.getByText("1 of 3")).toBeInTheDocument();
  });

  it("disables both buttons, shows Sending..., and ignores Escape while submitting", async () => {
    const user = userEvent.setup();
    const onDecide = vi.fn();
    render(<PermissionPrompt request={REQUEST} submittingDecision="allow" onDecide={onDecide} />);

    const allowButton = screen.getByRole("button", { name: "Sending..." });
    const denyButton = screen.getByRole("button", { name: "Deny & stop" });
    expect(allowButton).toBeDisabled();
    expect(denyButton).toBeDisabled();

    const region = screen.getByRole("region", { name: "Tool permission request" });
    region.focus();
    await user.keyboard("{Escape}");
    expect(onDecide).not.toHaveBeenCalled();
  });

  it("renders an inline retryable error when submission fails", () => {
    render(
      <PermissionPrompt request={REQUEST} error="server error. Try again." onDecide={vi.fn()} />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent("server error. Try again.");
    expect(screen.getByRole("button", { name: "Allow" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Deny & stop" })).toBeEnabled();
  });

  it("names a tool without a title of its own, such as an MCP tool", () => {
    render(
      <PermissionPrompt
        request={{ ...REQUEST, tool_name: "mcp__github__get_issue", preview: "" }}
        onDecide={vi.fn()}
      />,
    );

    expect(screen.getByText("Run github: get_issue?")).toBeInTheDocument();
  });

  it("names both the subagent and the script that made the call", () => {
    render(
      <PermissionPrompt
        request={{ ...REQUEST, agent: "Map the config", script: "Clean the build" }}
        onDecide={vi.fn()}
      />,
    );

    expect(screen.getByText("agent: Map the config")).toBeInTheDocument();
    expect(screen.getByText("Clean the build")).toBeInTheDocument();
  });
});
