import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import { GraphComposer } from "@/features/composer/GraphComposer";
import { composerApi } from "@/features/composer/api";
import recordingText from "@/features/composer/fixtures/oven.recording.jsonl?raw";

vi.mock("@/auth/AuthContext", () => ({ useAuth: () => ({ can: () => true }) }));
vi.mock("@/features/composer/ComposerCanvas", () => ({ ComposerCanvas: () => null }));

beforeEach(() => {
  vi.spyOn(composerApi, "listSavedGraphs").mockResolvedValue([]);
  vi.spyOn(composerApi, "loadLiveLibraryEntries").mockResolvedValue([{
    component: "gate@0.1.0", digest: `sha256:${"d".repeat(64)}`, builtIn: false,
    author: { kind: "member", name: "Test" }, source: { path: "src/lib.rs", text: "" },
    card: {
      title: "Debounce", category: "gate", role: "post-processing", settings: [], version: "0.1.0", learns: false,
      description: "Filter events",
      inputs: [{ name: "in", type: "event", shape: "per-feature", description: "Event" }],
      outputs: [{ name: "alarm", type: "alarm", shape: "per-feature", description: "Alarm" }],
    },
  }]);
  render(<MemoryRouter><GraphComposer /></MemoryRouter>);
});

function importRecording(text: () => Promise<string>) {
  fireEvent.change(screen.getByLabelText("Recording file"), { target: { files: [{ text }] } });
}

it("finds the imported recording's events when the matching graph is restored and keeps them across edits", async () => {
  const gate = await screen.findByRole("button", { name: /Debounce/ });
  const addGate = () => {
    fireEvent.click(gate);
    fireEvent.click(screen.getByText("Add to graph"));
    fireEvent.change(screen.getByLabelText(/fed by/), { target: { value: "spike.fired" } });
  };
  addGate();
  importRecording(async () => recordingText);
  await screen.findByText(/made for another version/);
  const replay = screen.getByRole("region", { name: "Replay" });
  expect(replay.textContent).toContain("Event markers need the matching graph.");
  expect(screen.getByText("Next event").hasAttribute("disabled")).toBe(true);

  fireEvent.click(screen.getByText("Remove step"));
  await waitFor(() => expect(screen.queryByText(/made for another version/)).toBeNull());
  expect(replay.textContent).toContain("45 ticks where something fired");
  expect(replay.textContent).toContain("Tick 556 of 1000");

  addGate();
  await screen.findByText(/made for another version/);
  expect(replay.textContent).toContain("45 ticks where something fired");
  fireEvent.click(screen.getByText("Next event"));
  expect(replay.textContent).toContain("Tick 593 of 1000");
});

it("ignores an earlier recording file that finishes loading after a new replay", async () => {
  let finish!: (text: string) => void;
  importRecording(() => new Promise(resolve => { finish = resolve; }));
  importRecording(async () => recordingText);
  await screen.findByText("45 ticks where something fired");
  fireEvent.click(screen.getByText("Next event"));
  await act(async () => finish(recordingText));
  expect(screen.getByRole("region", { name: "Replay" }).textContent).toContain("Tick 593 of 1000");
});

it("replays compatible readings from a different graph even while its event markers are unknown", async () => {
  const postMessage = vi.fn();
  vi.stubGlobal("Worker", class {
    postMessage = postMessage;
    terminate() {}
  });
  const header = { format: "aberration.recording/1", graph: "other", host: "test", from: 1, to: 1, ticks: 1, every: 1 };
  const tick = { time: 1, ports: { zones: [1, 2, 3], exhaust: 4 } };
  importRecording(async () => `${JSON.stringify(header)}\n${JSON.stringify(tick)}`);
  await screen.findByText(/made for another version/);
  fireEvent.click(screen.getByText("Replay in the browser"));
  expect(postMessage).toHaveBeenCalledWith(expect.objectContaining({ readings: [tick] }));
});
