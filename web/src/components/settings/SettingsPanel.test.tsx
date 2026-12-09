import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { SettingsResponse } from "@/api";
import { SettingsPanel } from "@/components/settings/SettingsPanel";
import { ThemeProvider } from "@/components/ThemeProvider";

const settings: SettingsResponse = {
  path: "/home/user/.mycode/config.json",
  exists: true,
  config: {},
  options: {
    provider_types: ["google"],
    permission_levels: ["safe"],
    permission_modes: ["ask"],
  },
  env: {},
  provider_type_env_vars: {},
  provider_type_default_models: {
    google: ["gemini-3.6-flash", "gemini-3.1-pro-preview"],
  },
};

function renderSettings() {
  const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
    new Response(JSON.stringify(settings), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
  vi.stubGlobal("fetch", fetchMock);
  render(
    <ThemeProvider>
      <SettingsPanel open onClose={() => {}} settings={settings} />
    </ThemeProvider>,
  );
  return { fetchMock };
}

async function saveSettings(user: ReturnType<typeof userEvent.setup>) {
  const saveButton = screen.getAllByRole("button", { name: "Save" }).at(0);
  if (!saveButton) throw new Error("Save button not found");
  await user.click(saveButton);
}

function savedConfig(fetchMock: ReturnType<typeof vi.fn<typeof fetch>>) {
  const [url, request] = fetchMock.mock.calls[0] ?? [];
  expect(url).toBe("/api/settings");
  expect(request?.method).toBe("PUT");
  return JSON.parse(String(request?.body)).config;
}

describe("SettingsPanel", () => {
  it("configures Exa search and persists its key", async () => {
    const user = userEvent.setup();
    const { fetchMock } = renderSettings();

    await user.selectOptions(screen.getByLabelText("Search"), "exa");
    expect(screen.getByText("key required")).toBeInTheDocument();
    await user.type(screen.getByLabelText("Exa key"), "exa-key");
    await saveSettings(user);

    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    expect(savedConfig(fetchMock).web).toEqual({
      fetch: "local",
      search: "exa",
      exa: { api_key: "exa-key" },
    });
  });

  it("names multi-control rows as accessible groups", async () => {
    const user = userEvent.setup();
    renderSettings();
    await user.click(screen.getByRole("button", { name: "Add provider" }));

    expect(screen.getByRole("group", { name: "Theme" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Level" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Mode" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Models" })).toBeInTheDocument();
    // The mobile permission select shares the Level label.
    expect(screen.getByRole("combobox", { name: "Level" })).toBeInTheDocument();
  });

  it("drafts from the loaded settings, keeps edits through a refetch and resets on reopen", async () => {
    const user = userEvent.setup();
    const loaded = { ...settings, config: { compact_threshold: 0.6 } };
    const panel = (open: boolean, current: SettingsResponse | null) => (
      <ThemeProvider>
        <SettingsPanel open={open} onClose={() => {}} settings={current} />
      </ThemeProvider>
    );
    const threshold = () => screen.getByLabelText("Compact");

    // Opened before the settings arrive.
    const { rerender } = render(panel(true, null));
    rerender(panel(true, loaded));
    expect(threshold()).toHaveValue(0.6);

    await user.clear(threshold());
    await user.type(threshold(), "0.7");
    // A background refetch hands over an equal but new response.
    rerender(panel(true, { ...loaded, env: { EXA_API_KEY: false } }));
    expect(threshold()).toHaveValue(0.7);

    rerender(panel(false, loaded));
    await waitFor(() => expect(screen.queryByLabelText("Compact")).toBeNull());
    rerender(panel(true, loaded));
    expect(threshold()).toHaveValue(0.6);
  });
});
